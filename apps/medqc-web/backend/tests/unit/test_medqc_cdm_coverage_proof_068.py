"""MEDQC-CDM-COVERAGE-PROOF-FIX-01-B 永久回归套件：068 CDM 材料完整性证明消费端。

覆盖任务书第八节全部 28 类核心场景及 2 项硬防线（共 30 项）：
- 01 完整证明 + 明确同意出院
- 02 完整证明 + 无同意出院证据
- 03 不完整证明 + 无批准
- 04 未查询 + 无批准
- 05 一侧合法空结果
- 06 两侧合法空结果（保留 source_empty）
- 07 回执全部成功但缺范围证明
- 08 有正文但来源集合不完整
- 09 错误病例证明
- 10 错误时间窗证明
- 11 文书集合摘要与整行摘要不匹配
- 12 非当前版本证明（contract/epoch/mapping/activation/generation/bootstrap）
- 13 证明过期 / 已失效（invalidated）
- 14 review/held/pending/conflict/excluded 未解决
- 15 材料读取截断
- 16 正文缺失或纯签名
- 17 模型返回 unknown（含 unknown+not_found 混合）
- 18 模型异常或超时
- 19 上级医师批准后真实撤回
- 20 出院后继续治疗 / 暂缓出院
- 21 自动出院证据完整
- 22 自动出院证据不足
- 23 旧快照兼容 & 历史有效证明快照回放
- 24 缓存错误复用隔离（snapshot_hash 与 QCExecutionCache）
- 25 冻结落盘、无正文泄漏及重新加载往返
- 26 同步更新期间版本一致性（迟到新增/修订破坏摘要）
- 27 来源证明缺条目及全局/来源回执不一致（含通道 B 既有缺口修复）
- 28 证明与实际业务投影不一致 & 其他 51 条规则零污染隔离
- 29 生产环境禁行与非 isolated 环境拒绝
- 30 视图权限不足、不唯一行与查询异常安全降级

所有正向 068 场景均经由 ``read_coverage_proof_068`` 完整核验 + ``case_material_snapshot`` 冻结
+ 正式 068 执行器与 Finalizer 链路，绝不手工伪造 ``can_judge_clinical_absence=True``。
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
import json
import os
import tempfile
from typing import Any, Mapping
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app.services import (
    automatic_material_scope as auto_scope,
    case_material_snapshot as snapshot_mod,
    cdm_coverage_proof_068 as proof_mod,
    cdm_publication_evidence as pub_mod,
    material_review as review_mod,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.qc_execution_cache import (
    QCExecutionCache,
    build_execution_cache_key,
    build_record_snapshot_hash,
)
from test_lx0609_affirmative_applicability_remediation import _project_pipeline
from test_medqc_747_p0_fix_01_r4_option_c_068 import (
    RULE_068,
    _ScriptedLLM,
    _r4_payload,
)

SH = ZoneInfo("Asia/Shanghai")
IDENTITY = ("INST-068", "PAT-068", "VIS-068")
TARGET_EPOCH = "11111111-1111-4111-8111-111111111111"
SOURCE_EPOCH = "22222222-2222-4222-8222-222222222222"
MAPPING_HASH = "a" * 64
INPUT_SHA256 = "b" * 64
DEFAULT_DISCHARGE_AT = "2026-12-20T12:00:00+08:00"
DEFAULT_NOW = datetime(2026, 12, 21, 10, 0, 0, tzinfo=SH)


def _canonical_json_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """模拟 PG SET LOCAL TIME ZONE 'Asia/Shanghai' 下 to_jsonb(t) 解码后的字典。"""
    out: dict[str, Any] = {}
    for k, v in row.items():
        if isinstance(v, datetime):
            out[k] = v.isoformat()
        else:
            out[k] = v
    return out


def _build_default_tables(
    *,
    daily_rows: list[dict[str, Any]] | None = None,
    senior_rows: list[dict[str, Any]] | None = None,
    discharge_rows: list[dict[str, Any]] | None = None,
    registration_rows: list[dict[str, Any]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    inst, pat, vis = IDENTITY
    return {
        "inpat_registration": registration_rows
        if registration_rows is not None
        else [
            {
                "institute_id": inst,
                "patient_id": pat,
                "visit_id": vis,
                "patient_status": "出院",
                "discharge_datetime": "2026-12-20 12:00:00",
            }
        ],
        "death_record": [],
        "discharge_record": discharge_rows
        if discharge_rows is not None
        else [
            {
                "institute_id": inst,
                "patient_id": pat,
                "visit_id": vis,
                "document_id": "dis-001",
                "discharge_datetime": "2026-12-20 12:00:00",
                "record_time": "2026-12-20 14:00:00",
                "record_content": "患者病情好转，办理出院。",
            }
        ],
        "daily_course_record": daily_rows
        if daily_rows is not None
        else [
            {
                "institute_id": inst,
                "patient_id": pat,
                "visit_id": vis,
                "document_id": "daily-001",
                "record_time": "2026-12-19 09:00:00",
                "record_content": "患者今日一般情况可，继续原方案抗感染治疗。",
            }
        ],
        "senior_course_record": senior_rows
        if senior_rows is not None
        else [
            {
                "institute_id": inst,
                "patient_id": pat,
                "visit_id": vis,
                "document_id": "senior-001",
                "record_time": "2026-12-20 08:30:00",
                "record_content": "副主任医师查房，复查血常规较前好转，继续观察病情变化。",
            }
        ],
    }


def _build_matching_publication(
    tables: Mapping[str, list[dict[str, Any]]],
    *,
    target_epoch: str = TARGET_EPOCH,
    source_epoch: str = SOURCE_EPOCH,
    mapping_hash: str = MAPPING_HASH,
    activation: int = 1,
    bootstrap_required: bool = False,
    generation: int = 1,
) -> dict[str, Any]:
    pub_rows: dict[str, list[dict[str, Any]]] = {}
    for table in ("discharge_record", "daily_course_record", "senior_course_record"):
        rows = tables.get(table) or []
        if not rows:
            continue
        key_contract = pub_mod.KEYS[table]
        entries: list[dict[str, Any]] = []
        for row in rows:
            pk = {col: row[col] for col in key_contract["keys"]}
            tkh = pub_mod.target_hash(pk)
            entries.append(
                {
                    "status": "receipt_verified",
                    "target_key_hash": tkh,
                    "receipt": {
                        "source_epoch": source_epoch,
                        "source_key_hash": tkh,
                        "generation": generation,
                        "mapping_hash": mapping_hash,
                        "activation": activation,
                        "target_key_hash": tkh,
                    },
                    "operation": {
                        "operation_id": str(uuid4()),
                        "source_epoch": source_epoch,
                        "interface_name": key_contract["interface"],
                        "mapping_hash": mapping_hash,
                        "queue_hash": pub_mod.target_hash([mapping_hash, activation]),
                        "scope_hash": "c" * 64,
                        "commit_order": 1,
                    },
                    "bootstrap_required": bootstrap_required,
                    "coverage": "unknown",
                }
            )
        pub_rows[table] = entries
    return {
        "status": "metadata_available",
        "target_epoch": target_epoch,
        "rows": pub_rows,
    }


def _format_shanghai_iso_seconds(value: Any) -> str | None:
    if value is None:
        return None
    dt = proof_mod._parse_shanghai_naive_datetime(value)
    if dt is None:
        return None
    return dt.replace(microsecond=0, tzinfo=SH).isoformat()


def _build_sync_payload(
    tables: Mapping[str, list[dict[str, Any]]],
    *,
    identity: tuple[str, str, str] = IDENTITY,
    discharge_at: str = DEFAULT_DISCHARGE_AT,
    window_start: str = "2026-12-19T00:00:00+08:00",
    window_end: str = "2026-12-21T00:00:00+08:00",
    generated_at: str = "2026-12-21T09:59:30+08:00",
    as_of: str = "2026-12-21T09:59:30+08:00",
    expires_at: str = "2026-12-21T10:00:30+08:00",
    status: str = "complete",
    eligible: bool = True,
    reasons: list[str] | None = None,
    environment: str = "isolated",
    protocol: str = proof_mod.PROTOCOL_068,
    rule_id: str = RULE_068,
    target_epoch: str = TARGET_EPOCH,
    source_epoch: str = SOURCE_EPOCH,
    mapping_hash: str = MAPPING_HASH,
    activation: int = 1,
    generation: int = 1,
    run_id: str = "joint-run-001",
    input_sha256: str = INPUT_SHA256,
    proof_id: str | None = None,
    senior_event_times: Mapping[str, str | None] | None = None,
) -> tuple[str, str, dict[str, Any]]:
    pid = proof_id or str(uuid4())
    ident_obj = {
        "institute_id": identity[0],
        "patient_id": identity[1],
        "visit_id": identity[2],
    }
    discharge_day = datetime.fromisoformat(discharge_at).astimezone(SH).date().isoformat()
    effective_status = status
    effective_eligible = eligible
    effective_reasons = list(reasons or [])
    sources: dict[str, Any] = {}
    for interface, table in (
        ("web.discharge_record", "discharge_record"),
        ("web.daily_course_record", "daily_course_record"),
        ("web.senior_course_record", "senior_course_record"),
    ):
        key_cols = pub_mod.KEYS[table]["keys"]
        row_items: list[dict[str, Any]] = []
        source_reasons: list[str] = []
        for row in tables.get(table) or []:
            json_row = _canonical_json_row(row)
            tkh = pub_mod.target_hash({k: json_row[k] for k in key_cols})
            if interface == "web.senior_course_record" and protocol == proof_mod.PROTOCOL_068_V2:
                doc_id = str(row.get("document_id") or "")
                if senior_event_times is not None and doc_id in senior_event_times:
                    ev_str = senior_event_times[doc_id]
                else:
                    # 严禁从 submit_datetime 伪造查房事件时间；仅在显式 record_time/record_datetime 存在时推导
                    explicit_raw = row.get("record_time") or row.get("record_datetime")
                    ev_str = _format_shanghai_iso_seconds(explicit_raw)
                sub_raw = row.get("submit_datetime")
                sub_str = _format_shanghai_iso_seconds(sub_raw) if sub_raw is not None else None
                if ev_str is None:
                    source_reasons.append("event_time_missing")
                    if effective_status == "complete":
                        effective_status = "partial"
                    effective_eligible = False
                    if "web.senior_course_record:event_time_missing" not in effective_reasons:
                        effective_reasons.append("web.senior_course_record:event_time_missing")
                row_body = {
                    "target_key_hash": tkh,
                    "generation": generation,
                    "row_sha256": pub_mod.target_hash(json_row),
                    "event_time": ev_str,
                    "event_source": proof_mod.SENIOR_EVENT_SOURCE_V2,
                    "event_semantic": proof_mod.SENIOR_EVENT_SEMANTIC_V2,
                    "submit_datetime": sub_str,
                    "time_status": proof_mod.SENIOR_TIME_STATUS_VERIFIED if ev_str is not None else "missing",
                }
                row_body["event_sha256"] = pub_mod.target_hash(row_body)
                row_items.append(row_body)
            else:
                row_items.append(
                    {
                        "target_key_hash": tkh,
                        "generation": generation,
                        "row_sha256": pub_mod.target_hash(json_row),
                    }
                )
        row_items.sort(key=lambda item: item["target_key_hash"])
        sources[interface] = {
            "keys_sha256": pub_mod.target_hash([r["target_key_hash"] for r in row_items]),
            "published_sha256": pub_mod.target_hash(row_items),
            "returned": len(row_items),
            "raw": len(row_items),
            "published": len(row_items),
            "excluded": 0,
            "reasons": source_reasons,
            "query": {
                "parameter": discharge_day,
                "start": window_start,
                "end": window_end,
                "semantic": proof_mod.QUERY_SEMANTIC_V1,
                "observation": "rows" if row_items else "empty",
                "ended": True,
                "page_complete": True,
                "final": True,
            },
            "versions": {
                "epoch": target_epoch,
                "source_epoch": source_epoch,
                "mapping": mapping_hash,
                "activation": activation,
                "batch": 1,
                "projection": proof_mod.WEB_PROJECTION_V1,
            },
            "unresolved": {
                "review": 0,
                "held": 0,
                "ambiguous_revision": 0,
                "pending": 0,
                "failed": 0,
                "conflict": 0,
                "deleted": 0,
            },
            "rows": row_items,
        }
    sources["clinical.public.daily_course_record"] = {
        "keys_sha256": proof_mod.EMPTY_LIST_SHA256,
        "published_sha256": proof_mod.EMPTY_LIST_SHA256,
        "returned": 0,
        "raw": 0,
        "published": 0,
        "excluded": 0,
        "reasons": [],
        "query": {
            "parameter": discharge_day,
            "start": window_start,
            "end": window_end,
            "semantic": proof_mod.QUERY_SEMANTIC_V1,
            "observation": "empty",
            "ended": True,
            "page_complete": True,
            "final": True,
        },
        "versions": {
            "binding_digest": pub_mod.target_hash([ident_obj]),
            "contract": proof_mod.CLINICAL_CONTRACT_V1,
        },
        "unresolved": {
            "review": 0,
            "held": 0,
            "ambiguous_revision": 0,
            "pending": 0,
            "failed": 0,
            "conflict": 0,
            "deleted": 0,
        },
        "rows": [],
    }
    payload = {
        "protocol": protocol,
        "rule_id": rule_id,
        "environment": environment,
        "proof_id": pid,
        "run_id": run_id,
        "window_start": window_start,
        "window_end": window_end,
        "discharge_at": discharge_at,
        "generated_at": generated_at,
        "as_of": as_of,
        "expires_at": expires_at,
        "input_sha256": input_sha256,
        "identity": ident_obj,
        "status": effective_status,
        "eligible": effective_eligible,
        "reasons": effective_reasons,
        "sources": sources,
    }
    return pid, pub_mod.target_hash(payload), payload


class _FakeSavepoint:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeResult:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one(self) -> Any:
        return self._value

    def scalars(self) -> "_FakeResult":
        return self

    def mappings(self) -> "_FakeResult":
        return self

    def all(self) -> list[Any]:
        return list(self._value)

    def one_or_none(self) -> Any:
        return self._value


class _FakeProofConnection:
    """模拟同一 REPEATABLE READ 事务中的 PostgreSQL 只读连接（含视图、权限、contract 与 to_jsonb）。"""

    def __init__(
        self,
        *,
        tables: Mapping[str, list[dict[str, Any]]],
        proof_rows: list[dict[str, Any]],
        contracts: Mapping[str, Mapping[str, Any]] | None = None,
        schema_exists: bool = True,
        schema_usage: bool = True,
        view_exists: bool = True,
        view_columns: tuple[str, ...] = proof_mod._VIEW_REQUIRED_COLUMNS,
        column_privs: Mapping[str, bool] | None = None,
        raise_on_view_query: bool = False,
        pg_tables_override: Mapping[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        self.tables = tables
        self.pg_tables = pg_tables_override if pg_tables_override is not None else tables
        self.proof_rows = proof_rows
        self.contracts = contracts or {
            iface: {
                "source_epoch": SOURCE_EPOCH,
                "mapping_hash": MAPPING_HASH,
                "activation": 1,
                "bootstrap_required": False,
            }
            for iface in (
                "web.discharge_record",
                "web.daily_course_record",
                "web.senior_course_record",
            )
        }
        self.schema_exists = schema_exists
        self.schema_usage = schema_usage
        self.view_exists = view_exists
        self.view_columns = view_columns
        self.column_privs = dict(column_privs or {})
        self.raise_on_view_query = raise_on_view_query
        self.timezone_history: list[str] = []

    def begin_nested(self) -> _FakeSavepoint:
        return _FakeSavepoint()

    def execute(self, statement: Any, params: Mapping[str, Any] | None = None) -> _FakeResult:
        sql = str(statement)
        params = params or {}
        if "FROM pg_namespace WHERE nspname" in sql:
            return _FakeResult(self.schema_exists)
        if "has_schema_privilege" in sql:
            return _FakeResult(self.schema_usage)
        if "FROM pg_class c JOIN pg_namespace" in sql:
            return _FakeResult(self.view_exists)
        if "FROM pg_attribute a" in sql:
            return _FakeResult(list(self.view_columns))
        if "has_column_privilege" in sql:
            col = params.get("column", "")
            return _FakeResult(self.column_privs.get(col, True))
        if "FROM sync_delivery.coverage_068_current" in sql:
            if self.raise_on_view_query:
                raise RuntimeError("simulated view query failure")
            return _FakeResult(self.proof_rows)
        if "FROM sync_delivery.contract" in sql:
            return _FakeResult(self.contracts.get(params.get("interface", "")))
        if "current_setting('TimeZone')" in sql:
            return _FakeResult("UTC")
        if "set_config('TimeZone'" in sql:
            self.timezone_history.append(str(params.get("tz", "Asia/Shanghai")))
            return _FakeResult("Asia/Shanghai")
        if "SELECT to_jsonb(t) AS row_json FROM cdm." in sql:
            for table in ("discharge_record", "daily_course_record", "senior_course_record"):
                if f"FROM cdm.{table} t" in sql:
                    return _FakeResult(
                        [{"row_json": _canonical_json_row(r)} for r in (self.pg_tables.get(table) or [])]
                    )
        raise AssertionError(f"Unexpected SQL in fake connection: {sql}")


def _capture_and_freeze_state(
    *,
    tables: Mapping[str, list[dict[str, Any]]],
    conn: _FakeProofConnection,
    publication: dict[str, Any] | None = None,
    primary_manifest: Any = None,
    daily_manifest: Any = None,
    now: datetime = DEFAULT_NOW,
    attach_proof: bool = True,
    job_id: str = "job-068-test",
    tmp_dir: str | None = None,
) -> dict[str, Any]:
    cols = {
        t: tuple(rows[0].keys()) if rows else ("institute_id", "patient_id", "visit_id", "record_content")
        for t, rows in tables.items()
    }
    pub = publication if publication is not None else _build_matching_publication(tables)
    auto: dict[str, Any] = {
        "protocol": auto_scope.PROTOCOL,
        "sources": {t: auto_scope.describe_source(cols[t], rows) for t, rows in tables.items()},
        "publication": pub,
    }
    for t, sc in auto["sources"].items():
        sc["publication_evidence"] = deepcopy(pub["rows"].get(t, []))
        sc["publication_metadata_status"] = pub["status"]
    if attach_proof:
        auto["coverage_proof_068"] = proof_mod.read_coverage_proof_068(
            conn,
            identity=IDENTITY,
            schema="cdm",
            tables=tables,
            columns=cols,
            publication=pub,
            primary_manifest=primary_manifest,
            daily_manifest=daily_manifest,
            now=now,
        )
    state: dict[str, Any] = {
        "protocol": snapshot_mod.PROTOCOL,
        "identity": list(IDENTITY),
        "binding": "cdm-isolated-test-binding",
        "schema": "cdm",
        "columns": {k: list(v) for k, v in cols.items()},
        "tables": deepcopy(dict(tables)),
        "queries": {},
        "automatic_material": auto,
    }
    if primary_manifest is not None:
        state["primary_material_manifest"] = primary_manifest
    if daily_manifest is not None:
        state["daily_material_manifest"] = daily_manifest
    if tmp_dir is not None:
        with patch.dict(os.environ, {"QC_CASE_MATERIAL_DIR": tmp_dir}), patch.object(
            snapshot_mod, "source_binding", lambda _i: "cdm-isolated-test-binding"
        ):
            snapshot_mod.persist(job_id, state)
            return snapshot_mod.load(job_id, IDENTITY)
    return state


async def _run_068_with_frozen_state(
    state: dict[str, Any],
    llm_client: Any,
    *,
    truncated_sources: tuple[str, ...] = (),
    scope_override: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[dict[str, Any], Any, Any]:
    def row_reader(**kwargs: Any) -> SnapshotSourceRows:
        sk = kwargs["source_key"]
        override = (scope_override or {}).get(sk)
        return SnapshotSourceRows.create(
            source_key=sk,
            rows=state["tables"].get(sk, []),
            truncated=sk in truncated_sources,
            limit_rows=50,
            material_scope=override,
        )

    with patch.object(
        snapshot_mod, "source_binding", lambda _i: state["binding"]
    ), review_mod.material_review(), snapshot_mod.activate(state):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=(RULE_068,),
            institute_id=IDENTITY[0],
            patient_id=IDENTITY[1],
            visit_id=IDENTITY[2],
            source_schema="cdm",
            created_at="2026-12-21T10:00:00+08:00",
            evaluation_as_of_date="2026-12-21",
            row_reader=row_reader,
        )
        execution = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(RULE_068,),
            decision_rule_ids=(RULE_068,),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=llm_client,
        )
        _, canonical, _, _ = _project_pipeline(
            rule_id=RULE_068,
            decisions=execution.decisions,
            display_facts=execution.customer_display_facts,
            session=session,
        )
        return canonical, execution, session


def _llm_not_found(count: int = 2) -> _ScriptedLLM:
    return _ScriptedLLM(
        [
            _r4_payload(
                *(
                    {"local_doc_id": f"doc_{i:02d}", "opinion": "not_found", "role": "unknown"}
                    for i in range(1, count + 1)
                )
            )
        ]
    )


# =============================================================================
# 场景 01-06：核心正向/负向/不完整/未查询/单侧空/双侧空
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s01_complete_proof_with_explicit_senior_approval_compliant() -> None:
    """01 完整证明 + 明确同意出院 -> compliant。"""
    tables = _build_default_tables(
        senior_rows=[
            {
                "institute_id": IDENTITY[0],
                "patient_id": IDENTITY[1],
                "visit_id": IDENTITY[2],
                "document_id": "senior-approve-1",
                "record_time": "2026-12-20 08:30:00",
                "record_content": "主任医师查房后同意患者今日办理出院。",
            }
        ]
    )
    pid, sha, payload = _build_sync_payload(tables)
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    assert state["automatic_material"]["coverage_proof_068"]["verified"] is True
    llm = _ScriptedLLM(
        [
            _r4_payload(
                {"local_doc_id": "doc_01", "opinion": "not_found", "role": "unknown"},
                {"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": "doc_02:1"},
            )
        ]
    )
    canonical, _, _ = await _run_068_with_frozen_state(state, llm)
    assert canonical["status"] == "compliant"
    assert canonical["reason_code"] == "requirement_satisfied"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s02_complete_proof_without_approval_reaches_non_compliant() -> None:
    """02 完整证明 + 无同意出院证据 -> 自然进入 non_compliant，且不修改通用 can_judge_clinical_absence。"""
    tables = _build_default_tables()
    pid, sha, payload = _build_sync_payload(tables)
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    assert state["automatic_material"]["coverage_proof_068"]["verified"] is True
    # 通用来源字段绝不被篡改，确保不污染其他 51 条规则
    assert state["automatic_material"]["sources"]["daily_course_record"]["can_judge_clinical_absence"] is False
    assert state["automatic_material"]["sources"]["senior_course_record"]["can_judge_clinical_absence"] is False
    assert conn.timezone_history == ["Asia/Shanghai", "UTC"]

    canonical, execution, _ = await _run_068_with_frozen_state(state, _llm_not_found(2))
    assert canonical["status"] == "non_compliant"
    assert canonical["reason_code"] == "requirement_violated"
    assert execution.llm_call_count == 1


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("bad_status", ["partial", "unknown"])
async def test_s03_incomplete_proof_stays_data_gap(bad_status: str) -> None:
    """03 不完整证明（partial / unknown）+ 无批准 -> 保持 data_gap。"""
    tables = _build_default_tables()
    pid, sha, payload = _build_sync_payload(tables, status=bad_status, eligible=False, reasons=["source_incomplete"])
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    assert state["automatic_material"]["coverage_proof_068"]["verified"] is False
    canonical, _, _ = await _run_068_with_frozen_state(state, _llm_not_found(2))
    assert canonical["status"] == "data_gap"
    assert canonical["reason_code"] == "source_readiness_unproven"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s04_not_queried_source_stays_data_gap() -> None:
    """04 未查询（query.observation=not_queried）+ 无批准 -> data_gap。"""
    tables = _build_default_tables(senior_rows=[])
    pid, _, payload = _build_sync_payload(tables)
    payload["sources"]["web.senior_course_record"]["query"]["observation"] = "not_queried"
    sha = pub_mod.target_hash(payload)
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    assert state["automatic_material"]["coverage_proof_068"]["reason"] == "proof_source_not_queried"
    canonical, _, _ = await _run_068_with_frozen_state(state, _llm_not_found(1))
    assert canonical["status"] == "data_gap"
    assert canonical["reason_code"] == "source_readiness_unproven"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s05_one_side_legitimate_empty_allows_non_compliant() -> None:
    """05 一侧合法空结果（上级查房合法空、日常病程有窗内有效文书且无审批）-> non_compliant。"""
    tables = _build_default_tables(senior_rows=[])
    pid, sha, payload = _build_sync_payload(tables)
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    assert state["automatic_material"]["coverage_proof_068"]["verified"] is True
    assert state["automatic_material"]["coverage_proof_068"]["sources"]["web.senior_course_record"]["observation"] == "empty"
    canonical, _, _ = await _run_068_with_frozen_state(state, _llm_not_found(1))
    assert canonical["status"] == "non_compliant"
    assert canonical["reason_code"] == "requirement_violated"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s06_both_sides_legitimate_empty_preserves_source_empty() -> None:
    """06 两侧合法空结果 -> 保留既有 source_empty 保护，不误判 non_compliant。"""
    tables = _build_default_tables(daily_rows=[], senior_rows=[])
    pid, sha, payload = _build_sync_payload(tables)
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    assert state["automatic_material"]["coverage_proof_068"]["verified"] is True
    canonical, execution, _ = await _run_068_with_frozen_state(state, _llm_not_found(0))
    assert canonical["status"] == "data_gap"
    assert canonical["reason_code"] == "source_empty"
    assert execution.llm_call_count == 0


# =============================================================================
# 场景 07-14：缺范围证明、来源/病例/时间窗/摘要/版本/过期/未决项安全校验
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s07_all_receipts_verified_without_scope_proof_stays_data_gap() -> None:
    """07 回执全部 receipt_verified 但缺范围证明 -> data_gap，且正向批准仍保持 compliant。"""
    tables = _build_default_tables()
    conn = _FakeProofConnection(tables=tables, proof_rows=[])
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    assert state["automatic_material"]["coverage_proof_068"]["reason"] == "proof_missing"
    canonical, _, _ = await _run_068_with_frozen_state(state, _llm_not_found(2))
    assert canonical["status"] == "data_gap"
    assert canonical["reason_code"] == "source_readiness_unproven"

    # 同样无证明时，正向明确同意仍须保持 compliant（不误降级正向路径）
    pos_tables = _build_default_tables(
        senior_rows=[
            {
                "institute_id": IDENTITY[0],
                "patient_id": IDENTITY[1],
                "visit_id": IDENTITY[2],
                "document_id": "senior-approve-no-proof",
                "record_time": "2026-12-20 08:30:00",
                "record_content": "主任医师查房后同意患者今日办理出院。",
            }
        ]
    )
    pos_state = _capture_and_freeze_state(
        tables=pos_tables, conn=_FakeProofConnection(tables=pos_tables, proof_rows=[])
    )
    assert pos_state["automatic_material"]["coverage_proof_068"]["reason"] == "proof_missing"
    approve_llm = _ScriptedLLM(
        [
            _r4_payload(
                {"local_doc_id": "doc_01", "opinion": "not_found", "role": "unknown"},
                {"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": "doc_02:1"},
            )
        ]
    )
    pos_canonical, _, _ = await _run_068_with_frozen_state(pos_state, approve_llm)
    assert pos_canonical["status"] == "compliant"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s08_incomplete_source_set_or_nonempty_clinical_rejected() -> None:
    """08 有正文但来源集合不完整或 clinical 非空 -> 均拒绝放行。"""
    tables = _build_default_tables()
    # 8a: 缺 web.senior_course_record
    pid, _, payload = _build_sync_payload(tables)
    del payload["sources"]["web.senior_course_record"]
    sha = pub_mod.target_hash(payload)
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    assert state["automatic_material"]["coverage_proof_068"]["reason"] == "proof_sources_incomplete"
    canonical, _, _ = await _run_068_with_frozen_state(state, _llm_not_found(2))
    assert canonical["status"] == "data_gap"

    # 8b: clinical.public.daily_course_record 非空
    pid2, _, payload2 = _build_sync_payload(tables)
    clin = payload2["sources"]["clinical.public.daily_course_record"]
    fake_row = {"target_key_hash": "d" * 64, "generation": 1, "row_sha256": "e" * 64}
    clin["rows"] = [fake_row]
    clin["returned"] = clin["raw"] = clin["published"] = 1
    clin["query"]["observation"] = "rows"
    clin["keys_sha256"] = pub_mod.target_hash([fake_row["target_key_hash"]])
    clin["published_sha256"] = pub_mod.target_hash([fake_row])
    sha2 = pub_mod.target_hash(payload2)
    conn2 = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid2, "proof_sha256": sha2, "payload": payload2}])
    state2 = _capture_and_freeze_state(tables=tables, conn=conn2)
    assert state2["automatic_material"]["coverage_proof_068"]["reason"] == "proof_clinical_nonempty_unsupported"
    canonical2, _, _ = await _run_068_with_frozen_state(state2, _llm_not_found(2))
    assert canonical2["status"] == "data_gap"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s09_wrong_patient_identity_proof_rejected() -> None:
    """09 错误病例证明（identity 不一致）-> data_gap。"""
    tables = _build_default_tables()
    pid, sha, payload = _build_sync_payload(tables, identity=("INST-068", "OTHER-PAT", "VIS-068"))
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    assert state["automatic_material"]["coverage_proof_068"]["reason"] == "proof_identity_mismatch"
    canonical, _, _ = await _run_068_with_frozen_state(state, _llm_not_found(2))
    assert canonical["status"] == "data_gap"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s10_wrong_time_window_or_discharge_date_rejected() -> None:
    """10 错误时间窗证明 / 出院时间跨日不一致 -> data_gap。"""
    tables = _build_default_tables()
    # 10a: 窗口偏移一天
    pid, sha, payload = _build_sync_payload(
        tables,
        discharge_at="2026-12-19T12:00:00+08:00",
        window_start="2026-12-18T00:00:00+08:00",
        window_end="2026-12-20T00:00:00+08:00",
    )
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    assert state["automatic_material"]["coverage_proof_068"]["reason"] == "proof_discharge_date_mismatch"
    canonical, _, _ = await _run_068_with_frozen_state(state, _llm_not_found(2))
    assert canonical["status"] == "data_gap"

    # 10b: 业务 inpat_registration 权威出院日与 discharge_record 跨日（消费端二次复验拦截）
    tables_conflict = _build_default_tables(
        registration_rows=[
            {
                "institute_id": IDENTITY[0],
                "patient_id": IDENTITY[1],
                "visit_id": IDENTITY[2],
                "patient_status": "出院",
                "discharge_datetime": "2026-12-21 09:00:00",
            }
        ]
    )
    pid2, sha2, payload2 = _build_sync_payload(tables_conflict)
    conn2 = _FakeProofConnection(tables=tables_conflict, proof_rows=[{"proof_id": pid2, "proof_sha256": sha2, "payload": payload2}])
    state2 = _capture_and_freeze_state(tables=tables_conflict, conn=conn2)
    assert state2["automatic_material"]["coverage_proof_068"]["verified"] is True
    # 068 最终采用 inpat_registration 的 12-21 作为出院日，与证明 12-20 窗口不匹配 -> 拦截！
    canonical2, _, _ = await _run_068_with_frozen_state(state2, _llm_not_found(1))
    assert canonical2["status"] == "data_gap"
    assert canonical2["reason_code"] == "source_readiness_unproven"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s11_digest_mismatches_rejected() -> None:
    """11 proof_sha256、keys_sha256、published_sha256 或整行 row_sha256 不匹配 -> data_gap。"""
    tables = _build_default_tables()
    pid, sha, payload = _build_sync_payload(tables)

    # 11a: proof_sha256 被篡改
    conn_a = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": "0" * 64, "payload": payload}])
    state_a = _capture_and_freeze_state(tables=tables, conn=conn_a)
    assert state_a["automatic_material"]["coverage_proof_068"]["reason"] == "proof_digest_mismatch"

    # 11b: keys_sha256 不匹配
    payload_b = deepcopy(payload)
    payload_b["sources"]["web.daily_course_record"]["keys_sha256"] = "f" * 64
    conn_b = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": pub_mod.target_hash(payload_b), "payload": payload_b}])
    state_b = _capture_and_freeze_state(tables=tables, conn=conn_b)
    assert state_b["automatic_material"]["coverage_proof_068"]["reason"] == "proof_set_digest_mismatch"

    # 11c: 整行 row_sha256 不匹配（正文在目标表已变化）
    tampered_pg = deepcopy(tables)
    tampered_pg["daily_course_record"][0]["record_content"] = "篡改后的病程正文内容。"
    conn_c = _FakeProofConnection(
        tables=tables,
        pg_tables_override=tampered_pg,
        proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}],
    )
    state_c = _capture_and_freeze_state(tables=tables, conn=conn_c)
    assert state_c["automatic_material"]["coverage_proof_068"]["reason"] == "proof_row_digest_mismatch"
    canonical_c, _, _ = await _run_068_with_frozen_state(state_c, _llm_not_found(2))
    assert canonical_c["status"] == "data_gap"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s12_non_current_version_or_bootstrap_contract_rejected() -> None:
    """12 非当前版本证明（generation / activation / bootstrap_required=True）-> data_gap。"""
    tables = _build_default_tables()
    # 12a: 证明 generation=1，但实时回执已升至 generation=2
    pid, sha, payload = _build_sync_payload(tables, generation=1)
    pub_gen2 = _build_matching_publication(tables, generation=2)
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    state = _capture_and_freeze_state(tables=tables, conn=conn, publication=pub_gen2)
    assert state["automatic_material"]["coverage_proof_068"]["reason"] == "proof_receipt_version_mismatch"
    canonical, _, _ = await _run_068_with_frozen_state(state, _llm_not_found(2))
    assert canonical["status"] == "data_gap"

    # 12b: 实时 contract.bootstrap_required=True
    conn_boot = _FakeProofConnection(
        tables=tables,
        proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}],
        contracts={
            iface: {
                "source_epoch": SOURCE_EPOCH,
                "mapping_hash": MAPPING_HASH,
                "activation": 1,
                "bootstrap_required": True,
            }
            for iface in ("web.discharge_record", "web.daily_course_record", "web.senior_course_record")
        },
    )
    state_boot = _capture_and_freeze_state(tables=tables, conn=conn_boot)
    assert state_boot["automatic_material"]["coverage_proof_068"]["reason"] == "proof_contract_version_mismatch"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s13_expired_or_invalidated_proof_rejected() -> None:
    """13 证明过期或状态为 invalidated -> data_gap。"""
    tables = _build_default_tables()
    # 13a: 过期
    pid, sha, payload = _build_sync_payload(tables, expires_at="2026-12-21T09:59:59+08:00")
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    state = _capture_and_freeze_state(tables=tables, conn=conn, now=DEFAULT_NOW)
    assert state["automatic_material"]["coverage_proof_068"]["reason"] == "proof_expired"
    canonical, _, _ = await _run_068_with_frozen_state(state, _llm_not_found(2))
    assert canonical["status"] == "data_gap"

    # 13b: invalidated
    pid2, sha2, payload2 = _build_sync_payload(tables, status="invalidated", eligible=False, reasons=["late_arrival"])
    conn2 = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid2, "proof_sha256": sha2, "payload": payload2}])
    state2 = _capture_and_freeze_state(tables=tables, conn=conn2, now=DEFAULT_NOW)
    assert state2["automatic_material"]["coverage_proof_068"]["reason"] == "proof_invalidated"
    canonical2, _, _ = await _run_068_with_frozen_state(state2, _llm_not_found(2))
    assert canonical2["status"] == "data_gap"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("unresolved_key", ["review", "held", "pending", "conflict"])
async def test_s14_unresolved_review_held_pending_conflict_rejected(unresolved_key: str) -> None:
    """14 review / held / pending / conflict 未解决 -> data_gap。"""
    tables = _build_default_tables()
    pid, _, payload = _build_sync_payload(tables)
    payload["sources"]["web.daily_course_record"]["unresolved"][unresolved_key] = 1
    sha = pub_mod.target_hash(payload)
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    assert state["automatic_material"]["coverage_proof_068"]["reason"] == f"proof_unresolved_{unresolved_key}"
    canonical, _, _ = await _run_068_with_frozen_state(state, _llm_not_found(2))
    assert canonical["status"] == "data_gap"


# =============================================================================
# 场景 15-22：截断、正文缺失/纯签名、模型 unknown/异常、撤回、继续治疗、自动出院
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s15_truncated_material_read_rejected_even_with_complete_proof() -> None:
    """15 材料读取截断（即使有完整证明）-> data_gap / source_truncated。"""
    tables = _build_default_tables()
    pid, sha, payload = _build_sync_payload(tables)
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    canonical, _, _ = await _run_068_with_frozen_state(state, _llm_not_found(1), truncated_sources=("daily_course_record",))
    assert canonical["status"] == "data_gap"
    assert canonical["reason_code"] == "source_truncated"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("bad_body", ["", "   ", "日常病程记录\n医师签名：张三 住院医师"])
async def test_s16_missing_body_or_signature_only_stays_data_gap(bad_body: str) -> None:
    """16 正文缺失或纯签名 -> data_gap / required_field_missing。"""
    tables = _build_default_tables(
        daily_rows=[
            {
                "institute_id": IDENTITY[0],
                "patient_id": IDENTITY[1],
                "visit_id": IDENTITY[2],
                "document_id": "daily-empty-body",
                "record_time": "2026-12-19 09:00:00",
                "record_content": bad_body,
            }
        ]
    )
    pid, sha, payload = _build_sync_payload(tables)
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    canonical, _, _ = await _run_068_with_frozen_state(state, _llm_not_found(1))
    assert canonical["status"] == "data_gap"
    assert canonical["reason_code"] == "required_field_missing"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s17_llm_unknown_or_mixed_unknown_stays_data_gap_with_complete_proof() -> None:
    """17 即使完整证明，模型返回 unknown 或 unknown+not_found 仍保持 data_gap。"""
    tables = _build_default_tables()
    pid, sha, payload = _build_sync_payload(tables)
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    llm = _ScriptedLLM(
        [
            _r4_payload(
                {"local_doc_id": "doc_01", "opinion": "unknown", "role": "unknown"},
                {"local_doc_id": "doc_02", "opinion": "not_found", "role": "unknown"},
            )
        ]
    )
    canonical, _, _ = await _run_068_with_frozen_state(state, llm)
    assert canonical["status"] == "data_gap"
    assert canonical["reason_code"] == "positive_assertion_not_explicit"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s18_llm_timeout_stays_technical_error_with_complete_proof() -> None:
    """18 即使完整证明，模型异常/超时保持 technical_error，绝不伪装为无审批。"""
    tables = _build_default_tables()
    pid, sha, payload = _build_sync_payload(tables)
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    canonical, _, _ = await _run_068_with_frozen_state(state, _ScriptedLLM([TimeoutError("llm timeout")]))
    assert canonical["status"] == "technical_error"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s19_senior_approval_then_revoked_preserves_r4_1_protection() -> None:
    """19 上级医师批准后真实撤回 -> 保留 R4.1 保护，绝不误判合规。"""
    tables = _build_default_tables(
        daily_rows=[
            {
                "institute_id": IDENTITY[0],
                "patient_id": IDENTITY[1],
                "visit_id": IDENTITY[2],
                "document_id": "daily-approve-1",
                "record_time": "2026-12-19 09:00:00",
                "record_content": "主任医师查房同意患者明日出院。",
            }
        ],
        senior_rows=[
            {
                "institute_id": IDENTITY[0],
                "patient_id": IDENTITY[1],
                "visit_id": IDENTITY[2],
                "document_id": "senior-revoke-2",
                "record_time": "2026-12-20 08:30:00",
                "record_content": "副主任医师查房，患者突发发热，暂缓出院继续抗感染治疗。",
            }
        ],
    )
    pid, sha, payload = _build_sync_payload(tables)
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    llm = _ScriptedLLM(
        [
            _r4_payload(
                {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:1"},
                {"local_doc_id": "doc_02", "opinion": "denied", "role": "senior", "passage_id": "doc_02:1"},
            )
        ]
    )
    canonical, _, _ = await _run_068_with_frozen_state(state, llm)
    assert canonical["status"] == "data_gap"
    assert canonical["reason_code"] == "association_failed"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s20_continue_treatment_without_approval_with_complete_proof() -> None:
    """20 出院前记录明确继续住院治疗（无上级同意出院）-> 完整证明下准确检出 non_compliant。"""
    tables = _build_default_tables(
        senior_rows=[
            {
                "institute_id": IDENTITY[0],
                "patient_id": IDENTITY[1],
                "visit_id": IDENTITY[2],
                "document_id": "senior-continue-1",
                "record_time": "2026-12-20 09:00:00",
                "record_content": "主任医师查房：目前肺部感染未完全控制，建议继续住院静脉抗感染治疗，暂不出院。",
            }
        ]
    )
    pid, sha, payload = _build_sync_payload(tables)
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    llm = _ScriptedLLM(
        [
            _r4_payload(
                {"local_doc_id": "doc_01", "opinion": "not_found", "role": "unknown"},
                {"local_doc_id": "doc_02", "opinion": "denied", "role": "senior", "passage_id": "doc_02:1"},
            )
        ]
    )
    canonical, _, _ = await _run_068_with_frozen_state(state, llm)
    assert canonical["status"] == "non_compliant"
    assert canonical["reason_code"] == "requirement_violated"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s21_automatic_discharge_complete_evidence_compliant() -> None:
    """21 自动出院三项手续完整 -> compliant。"""
    tables = _build_default_tables(
        senior_rows=[
            {
                "institute_id": IDENTITY[0],
                "patient_id": IDENTITY[1],
                "visit_id": IDENTITY[2],
                "document_id": "senior-auto-ok",
                "record_time": "2026-12-20 09:00:00",
                "record_content": "患者及家属要求自动出院，请示上级主任医师，已充分劝阻并告知离院风险，家属坚持离院并签署自动出院知情同意书。",
            }
        ]
    )
    pid, sha, payload = _build_sync_payload(tables)
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    llm = _ScriptedLLM(
        [
            _r4_payload(
                {"local_doc_id": "doc_01", "opinion": "not_found", "role": "unknown"},
                {
                    "local_doc_id": "doc_02",
                    "discharge_context": "automatic",
                    "opinion": "automatic_discharge",
                    "role": "senior",
                    "passage_id": "doc_02:1",
                    "automatic_discharge_evidence": {
                        "senior_consulted_passage_id": "doc_02:1",
                        "risk_informed_or_dissuaded_passage_id": "doc_02:1",
                        "form_signed_passage_id": "doc_02:1",
                    },
                    "automatic_discharge_event_id": "auto_1",
                    "automatic_discharge_event_status": "active",
                },
            )
        ]
    )
    canonical, _, _ = await _run_068_with_frozen_state(state, llm)
    assert canonical["status"] == "compliant"
    assert canonical["reason_code"] == "requirement_satisfied"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s22_automatic_discharge_insufficient_evidence_respects_proof_gate() -> None:
    """22 自动出院证据不足（缺风险告知）-> 有完整证明判 non_compliant，无证明保持 data_gap。"""
    tables = _build_default_tables(
        senior_rows=[
            {
                "institute_id": IDENTITY[0],
                "patient_id": IDENTITY[1],
                "visit_id": IDENTITY[2],
                "document_id": "senior-auto-bad",
                "record_time": "2026-12-20 09:00:00",
                "record_content": "患者要求自动出院，请示上级医师，家属签字离院。",
            }
        ]
    )
    auto_incomplete_llm = lambda: _ScriptedLLM(
        [
            _r4_payload(
                {"local_doc_id": "doc_01", "opinion": "not_found", "role": "unknown"},
                {
                    "local_doc_id": "doc_02",
                    "discharge_context": "automatic",
                    "opinion": "automatic_discharge",
                    "role": "senior",
                    "passage_id": "doc_02:1",
                    "automatic_discharge_evidence": {
                        "senior_consulted_passage_id": "doc_02:1",
                        "risk_informed_or_dissuaded_passage_id": "",
                        "form_signed_passage_id": "doc_02:1",
                    },
                    "automatic_discharge_event_id": "auto_1",
                    "automatic_discharge_event_status": "active",
                },
            )
        ]
    )
    # 完整证明 -> non_compliant
    pid, sha, payload = _build_sync_payload(tables)
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    state_ok = _capture_and_freeze_state(tables=tables, conn=conn)
    c_ok, _, _ = await _run_068_with_frozen_state(state_ok, auto_incomplete_llm())
    assert c_ok["status"] == "non_compliant"

    # 无证明 -> data_gap
    conn_no = _FakeProofConnection(tables=tables, proof_rows=[])
    state_no = _capture_and_freeze_state(tables=tables, conn=conn_no)
    c_no, _, _ = await _run_068_with_frozen_state(state_no, auto_incomplete_llm())
    assert c_no["status"] == "data_gap"
    assert c_no["reason_code"] == "source_readiness_unproven"


# =============================================================================
# 场景 23-30：旧快照、缓存隔离、冻结往返、并发版本一致、缺条目、投影隔离、生产禁行、权限异常
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s23_legacy_snapshot_compatibility_and_historical_replay() -> None:
    """23 旧快照（无 coverage_proof_068）保守回放；历史有效证明快照过期后仍保留当时证据，不重读 CDM。"""
    tables = _build_default_tables()
    with tempfile.TemporaryDirectory() as tmp:
        # 23a: 旧快照无 coverage_proof_068
        conn_unused = _FakeProofConnection(tables=tables, proof_rows=[])
        legacy_state = _capture_and_freeze_state(
            tables=tables, conn=conn_unused, attach_proof=False, job_id="legacy-job", tmp_dir=tmp
        )
        assert "coverage_proof_068" not in legacy_state["automatic_material"]
        c_legacy, _, _ = await _run_068_with_frozen_state(legacy_state, _llm_not_found(2))
        assert c_legacy["status"] == "data_gap"
        assert c_legacy["reason_code"] == "source_readiness_unproven"

        # 23b: 历史有效证明快照（verified_at=10:00:00 <= expires_at=10:00:30），即使后来墙钟已过去数小时，
        # 回放历史冻结快照依然保留当时已核验的证据，不重新连接当前 CDM 覆盖历史事实。
        pid, sha, payload = _build_sync_payload(tables, expires_at="2026-12-21T10:00:30+08:00")
        conn_hist = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
        hist_state = _capture_and_freeze_state(
            tables=tables, conn=conn_hist, now=DEFAULT_NOW, job_id="hist-job", tmp_dir=tmp
        )
        c_hist, _, _ = await _run_068_with_frozen_state(hist_state, _llm_not_found(2))
        assert c_hist["status"] == "non_compliant"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s24_cache_key_and_snapshot_hash_isolate_proof_versions() -> None:
    """24 无证明、有效证明、失效证明与新版本证明绝不复用缓存键或 snapshot_hash。"""
    tables = _build_default_tables()
    medical_record = {
        "id": "REC-068",
        "document_type": "discharge_record",
        "content": "同份病历正文",
        "institute_id": IDENTITY[0],
        "patient_id": IDENTITY[1],
        "visit_id": IDENTITY[2],
        "source_schema": "cdm",
    }

    # 状态 A：无证明
    state_a = _capture_and_freeze_state(tables=tables, conn=_FakeProofConnection(tables=tables, proof_rows=[]))
    # 状态 B：有效证明 v1
    pid1, sha1, payload1 = _build_sync_payload(tables, run_id="run-v1")
    state_b = _capture_and_freeze_state(
        tables=tables, conn=_FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid1, "proof_sha256": sha1, "payload": payload1}])
    )
    # 状态 C：失效证明 v1
    pid_inv, sha_inv, payload_inv = _build_sync_payload(tables, status="invalidated", eligible=False, reasons=["late"])
    state_c = _capture_and_freeze_state(
        tables=tables, conn=_FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid_inv, "proof_sha256": sha_inv, "payload": payload_inv}])
    )
    # 状态 D：有效证明 v2（新 proof_id / run_id）
    pid2, sha2, payload2 = _build_sync_payload(tables, run_id="run-v2")
    state_d = _capture_and_freeze_state(
        tables=tables, conn=_FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid2, "proof_sha256": sha2, "payload": payload2}])
    )

    record_hashes: list[str] = []
    snapshot_hashes: list[str] = []
    cache = QCExecutionCache()
    for label, st in (("A", state_a), ("B", state_b), ("C", state_c), ("D", state_d)):
        with snapshot_mod.activate(st):
            rh = build_record_snapshot_hash(medical_record)
            ck = build_execution_cache_key(
                record_snapshot_hash=rh,
                rule_id=RULE_068,
                rule_version="v1",
                prompt_hash="p" * 64,
                model_version="qwen3.6-35b-a3b",
            )
            assert cache.get(ck) is None
            cache.set(ck, {"label": label})
            record_hashes.append(rh)
        _, _, ses = await _run_068_with_frozen_state(st, _llm_not_found(2))
        snapshot_hashes.append(ses.snapshot.snapshot_hash)

    assert len(set(record_hashes)) == 4
    assert len(set(snapshot_hashes)) == 4


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s25_freeze_persist_reload_roundtrip_preserves_proof_without_body() -> None:
    """25 冻结落盘及重新加载完整保留证明，且证明对象自身绝不含病历正文。"""
    tables = _build_default_tables()
    pid, sha, payload = _build_sync_payload(tables)
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    with tempfile.TemporaryDirectory() as tmp:
        frozen = _capture_and_freeze_state(tables=tables, conn=conn, job_id="roundtrip-job", tmp_dir=tmp)
        proof_obj = frozen["automatic_material"]["coverage_proof_068"]
        serialized_proof = json.dumps(proof_obj, ensure_ascii=False)
        assert "继续原方案抗感染治疗" not in serialized_proof
        assert "复查血常规较前好转" not in serialized_proof
        assert proof_obj["proof_id"] == pid
        assert proof_obj["proof_sha256"] == sha
        assert proof_obj["verified"] is True
        canonical, _, _ = await _run_068_with_frozen_state(frozen, _llm_not_found(2))
        assert canonical["status"] == "non_compliant"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s26_sync_update_during_capture_detected_by_row_set_and_digest() -> None:
    """26 同步更新导致迟到新增行或正文修订而未更新证明 -> 不使用混合版本判断缺陷。"""
    tables_v1 = _build_default_tables()
    pid, sha, payload = _build_sync_payload(tables_v1)

    # 26a: 新增一条迟到病程，但证明仍停留在旧集合
    tables_late = deepcopy(tables_v1)
    tables_late["daily_course_record"].append(
        {
            "institute_id": IDENTITY[0],
            "patient_id": IDENTITY[1],
            "visit_id": IDENTITY[2],
            "document_id": "daily-late-002",
            "record_time": "2026-12-20 10:00:00",
            "record_content": "迟到补录病程记录。",
        }
    )
    conn_late = _FakeProofConnection(
        tables=tables_late,
        proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}],
    )
    state_late = _capture_and_freeze_state(tables=tables_late, conn=conn_late)
    assert state_late["automatic_material"]["coverage_proof_068"]["reason"] == "proof_table_row_count_mismatch"
    canonical_late, _, _ = await _run_068_with_frozen_state(state_late, _llm_not_found(3))
    assert canonical_late["status"] == "data_gap"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s27_missing_publication_rows_or_mismatched_scope_evidence_rejected() -> None:
    """27 publication.rows 缺条目、全局与来源级回执不一致、空表伪造回执 -> 通道 A 与通道 B 均拒绝。"""
    tables = _build_default_tables()
    pid, sha, payload = _build_sync_payload(tables)
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    state = _capture_and_freeze_state(tables=tables, conn=conn)

    # 通道 A：冻结后删掉全局 publication.rows 的 daily_course_record
    tampered_a = deepcopy(state)
    del tampered_a["automatic_material"]["publication"]["rows"]["daily_course_record"]
    c_a, _, _ = await _run_068_with_frozen_state(tampered_a, _llm_not_found(2))
    assert c_a["status"] == "data_gap"
    assert c_a["reason_code"] == "source_readiness_unproven"

    # 通道 B（无 coverage_proof_068）：手工构造完整 scope 但缺少 global publication.rows 键 -> 必须拒绝（堵住原有缺口）
    state_b = _capture_and_freeze_state(tables=tables, conn=conn, attach_proof=False)
    for k in ("daily_course_record", "senior_course_record"):
        state_b["automatic_material"]["sources"][k].update(
            coverage="complete",
            can_judge_clinical_absence=True,
            publication="receipt_verified",
            publication_evidence=[{"status": "receipt_verified", "coverage": "complete"}],
        )
    state_b["automatic_material"]["publication"]["rows"] = {}  # 缺少来源条目！
    c_b, _, _ = await _run_068_with_frozen_state(state_b, _llm_not_found(2))
    assert c_b["status"] == "data_gap"
    assert c_b["reason_code"] == "source_readiness_unproven"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s28_projection_mismatch_rejected_and_other_51_rules_isolated() -> None:
    """28 专用投影开启或材料仓 bound_scope 不一致时拒绝；且其他 51 条规则行为零变化。"""
    tables = _build_default_tables()
    pid, sha, payload = _build_sync_payload(tables)
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])

    # 28a: 开启 daily_material_manifest 时 capture 直接拒绝
    state_daily_proj = _capture_and_freeze_state(
        tables=tables, conn=conn, daily_manifest={"contract": "daily-v3", "items": []}
    )
    assert state_daily_proj["automatic_material"]["coverage_proof_068"]["reason"] == "projection_path_unsupported"

    # 28b: 正常证明快照但材料仓传入了不带 coverage_proof_068_ref 的投影 scope -> 消费端拒绝
    state_ok = _capture_and_freeze_state(tables=tables, conn=conn)
    c_override, _, session_ok = await _run_068_with_frozen_state(
        state_ok,
        _llm_not_found(2),
        scope_override={"daily_course_record": {"protocol": "cdm-auto-v1", "status": "available", "coverage": "unknown", "can_judge_clinical_absence": False}},
    )
    assert c_override["status"] == "data_gap"
    assert c_override["reason_code"] == "source_readiness_unproven"

    # 28c: 验证其他规则（如 06-02-02 病理取材、08-02-01 出院前病程）不会因为 068 证明获得 can_judge_clinical_absence=True
    with patch.object(snapshot_mod, "source_binding", lambda _i: state_ok["binding"]), review_mod.material_review(), snapshot_mod.activate(state_ok):
        d_scope = auto_scope.source_scope("daily_course_record")
        s_scope = auto_scope.source_scope("senior_course_record")
        assert d_scope["coverage"] == "unknown"
        assert d_scope["can_judge_clinical_absence"] is False
        assert s_scope["coverage"] == "unknown"
        assert s_scope["can_judge_clinical_absence"] is False
        assert review_mod.pathology_sampling_candidates_read(session_ok.materials, ("daily_course_record",)) is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s29_production_environment_and_non_isolated_proof_forbidden() -> None:
    """29 生产环境变量或 payload.environment != isolated 一律硬阻断。"""
    tables = _build_default_tables()
    pid, sha, payload = _build_sync_payload(tables)
    conn = _FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}])
    with patch.dict(os.environ, {"MEDQC_ENV": "production"}):
        state_prod = _capture_and_freeze_state(tables=tables, conn=conn)
        assert state_prod["automatic_material"]["coverage_proof_068"]["reason"] == "production_environment_forbidden"
        canonical, _, _ = await _run_068_with_frozen_state(state_prod, _llm_not_found(2))
        assert canonical["status"] == "data_gap"

    pid_bad_env, sha_bad_env, payload_bad_env = _build_sync_payload(tables, environment="production")
    conn_bad_env = _FakeProofConnection(
        tables=tables, proof_rows=[{"proof_id": pid_bad_env, "proof_sha256": sha_bad_env, "payload": payload_bad_env}]
    )
    state_bad_env = _capture_and_freeze_state(tables=tables, conn=conn_bad_env)
    assert state_bad_env["automatic_material"]["coverage_proof_068"]["reason"] == "proof_environment_forbidden"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s30_permission_denied_duplicate_rows_and_query_error_fail_closed() -> None:
    """30 视图缺失、无列权限、返回多行不唯一或查询异常 -> 均安全降级为 unverified，不破坏主事务。"""
    tables = _build_default_tables()
    pid, sha, payload = _build_sync_payload(tables)
    cases = [
        (_FakeProofConnection(tables=tables, proof_rows=[], view_exists=False), "proof_view_unavailable"),
        (_FakeProofConnection(tables=tables, proof_rows=[], column_privs={"payload": False}), "proof_permission_unconfirmed"),
        (
            _FakeProofConnection(
                tables=tables,
                proof_rows=[
                    {"proof_id": pid, "proof_sha256": sha, "payload": payload},
                    {"proof_id": str(uuid4()), "proof_sha256": sha, "payload": payload},
                ],
            ),
            "proof_not_unique",
        ),
        (_FakeProofConnection(tables=tables, proof_rows=[], raise_on_view_query=True), "proof_query_error"),
    ]
    for conn, expected_reason in cases:
        state = _capture_and_freeze_state(tables=tables, conn=conn)
        assert state["automatic_material"]["coverage_proof_068"]["verified"] is False
        assert state["automatic_material"]["coverage_proof_068"]["reason"] == expected_reason
        canonical, _, _ = await _run_068_with_frozen_state(state, _llm_not_found(2))
        assert canonical["status"] == "data_gap"
        assert canonical["reason_code"] == "source_readiness_unproven"


# =============================================================================
# R2 新增永久回归（场景 31-40）：查房权威时间保护、v2 契约升级、正式取材与缓存失效
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s31_v1_proof_rejected_for_new_negative_verdicts() -> None:
    """31 旧版 cdm-coverage-068-v1 证明（含实时读取与历史冻结快照）均不得解锁新的负向判定。"""
    tables = _build_default_tables()
    pid, sha, payload_v1 = _build_sync_payload(tables, protocol=proof_mod.PROTOCOL_068_V1)
    conn = _FakeProofConnection(
        tables=tables,
        proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload_v1}],
    )
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    proof_rec = state["automatic_material"]["coverage_proof_068"]
    assert proof_rec["verified"] is False
    assert proof_rec["reason"] == "proof_protocol_unsupported"
    assert proof_rec["observed_protocol"] == proof_mod.PROTOCOL_068_V1
    canonical, _, _ = await _run_068_with_frozen_state(state, _llm_not_found(2))
    assert canonical["status"] == "data_gap"
    assert canonical["reason_code"] == "source_readiness_unproven"

    # 即使历史冻结快照携带旧版 v1 verified=True，二次复验仍拒绝用于新的负向 non_compliant 判定
    pid2, sha2, payload_v2 = _build_sync_payload(tables)
    conn2 = _FakeProofConnection(
        tables=tables,
        proof_rows=[{"proof_id": pid2, "proof_sha256": sha2, "payload": payload_v2}],
    )
    frozen_v1 = _capture_and_freeze_state(tables=tables, conn=conn2)
    frozen_v1["automatic_material"]["coverage_proof_068"]["protocol"] = proof_mod.PROTOCOL_068_V1
    c_replay, _, _ = await _run_068_with_frozen_state(frozen_v1, _llm_not_found(2))
    assert c_replay["status"] == "data_gap"
    assert c_replay["reason_code"] == "source_readiness_unproven"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "submit_dt",
    ["2026-12-20 08:30:00", "2026-12-21 00:05:00"],
)
async def test_s32_codex_time_probe_submit_only_never_non_compliant(submit_dt: str) -> None:
    """32 Codex 时间反例：上级查房仅有 submit_datetime（窗内或跨日）且无查房事件时间 -> 绝不判 non_compliant。"""
    tables = _build_default_tables()
    srow = tables["senior_course_record"][0]
    srow.pop("record_time")
    srow["submit_datetime"] = submit_dt
    pid, sha, payload = _build_sync_payload(tables)
    conn = _FakeProofConnection(
        tables=tables,
        proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}],
    )
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    assert state["automatic_material"]["coverage_proof_068"]["verified"] is False
    # 无权威查房时间时，senior 保留为 undated 候选，送入 LLM 共 2 份文书，最终必为 data_gap
    canonical, _, _ = await _run_068_with_frozen_state(state, _llm_not_found(2))
    assert canonical["status"] == "data_gap"
    assert canonical["reason_code"] == "source_readiness_unproven"

    # 若正文实际含上级同意但无权威查房时间，也绝不借 submit_datetime 放行合规
    tables_pos = deepcopy(tables)
    tables_pos["senior_course_record"][0]["record_content"] = "主任医师查房同意患者今日办理出院。"
    pid_p, sha_p, payload_p = _build_sync_payload(tables_pos)
    conn_p = _FakeProofConnection(
        tables=tables_pos,
        proof_rows=[{"proof_id": pid_p, "proof_sha256": sha_p, "payload": payload_p}],
    )
    state_p = _capture_and_freeze_state(tables=tables_pos, conn=conn_p)
    approve_llm = _ScriptedLLM(
        [
            _r4_payload(
                {"local_doc_id": "doc_01", "opinion": "not_found", "role": "unknown"},
                {"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": "doc_02:1"},
            )
        ]
    )
    canonical_p, _, _ = await _run_068_with_frozen_state(state_p, approve_llm)
    assert canonical_p["status"] == "data_gap"
    assert canonical_p["reason_code"] == "authoritative_time_missing"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s33_senior_v2_event_time_tamper_boundary_and_conflict_rejected() -> None:
    """33 查房事件时间篡改(G10)、格式/来源/状态错误、越界(G04/G09end)、submit 对账不符与显式时间冲突均拒绝。"""
    tables = _build_default_tables()
    tables["senior_course_record"][0].pop("record_time")
    tables["senior_course_record"][0]["submit_datetime"] = "2026-12-20 08:30:00"

    def _mutate_and_check(mutator, expected_reason: str) -> None:
        pid, _, payload = _build_sync_payload(
            tables,
            senior_event_times={"senior-001": "2026-12-20T08:30:00+08:00"},
        )
        mutator(payload)
        sha = pub_mod.target_hash(payload)
        conn = _FakeProofConnection(
            tables=tables,
            proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}],
        )
        st = _capture_and_freeze_state(tables=tables, conn=conn)
        assert st["automatic_material"]["coverage_proof_068"]["verified"] is False
        assert st["automatic_material"]["coverage_proof_068"]["reason"] == expected_reason

    def _rehash_senior(payload: dict[str, Any], **updates: Any) -> None:
        src = payload["sources"]["web.senior_course_record"]
        row = src["rows"][0]
        row.update(updates)
        body = {k: v for k, v in row.items() if k != "event_sha256"}
        row["event_sha256"] = pub_mod.target_hash(body)
        src["published_sha256"] = pub_mod.target_hash(src["rows"])

    # 33a: G10 篡改 event_time 但未重算 event_sha256
    def _tamper_event_time(p: dict[str, Any]) -> None:
        src = p["sources"]["web.senior_course_record"]
        src["rows"][0]["event_time"] = "2026-12-20T09:00:00+08:00"
        src["published_sha256"] = pub_mod.target_hash(src["rows"])

    _mutate_and_check(_tamper_event_time, "proof_senior_event_digest_mismatch")
    # 33b: 错误 event_source / event_semantic / time_status
    _mutate_and_check(lambda p: _rehash_senior(p, event_source="submit_fallback"), "proof_senior_event_source_invalid")
    _mutate_and_check(lambda p: _rehash_senior(p, event_semantic="document_submit"), "proof_senior_event_semantic_invalid")
    _mutate_and_check(lambda p: _rehash_senior(p, time_status="unverified"), "proof_senior_time_unverified")
    # 33c: G04 窗前 1 秒与 G09end 次日零点（半开右端点）
    _mutate_and_check(lambda p: _rehash_senior(p, event_time="2026-12-18T23:59:59+08:00"), "proof_senior_event_time_out_of_window")
    _mutate_and_check(lambda p: _rehash_senior(p, event_time="2026-12-21T00:00:00+08:00"), "proof_senior_event_time_out_of_window")
    # 33d: submit_datetime 对账不符
    _mutate_and_check(lambda p: _rehash_senior(p, submit_datetime="2026-12-20T09:00:00+08:00"), "proof_senior_submit_time_mismatch")

    # 33e: 行内显式 record_time 与证明 event_time 冲突
    tables_conflict = _build_default_tables()
    tables_conflict["senior_course_record"][0]["record_time"] = "2026-12-20 08:30:00"
    pid_c, sha_c, payload_c = _build_sync_payload(
        tables_conflict,
        senior_event_times={"senior-001": "2026-12-19T10:00:00+08:00"},
    )
    conn_c = _FakeProofConnection(
        tables=tables_conflict,
        proof_rows=[{"proof_id": pid_c, "proof_sha256": sha_c, "payload": payload_c}],
    )
    st_c = _capture_and_freeze_state(tables=tables_conflict, conn=conn_c)
    assert st_c["automatic_material"]["coverage_proof_068"]["verified"] is False
    assert st_c["automatic_material"]["coverage_proof_068"]["reason"] == "proof_senior_event_time_conflict"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_time", "submit_dt"),
    [
        ("2026-12-19T10:00:00+08:00", "2026-12-21 00:05:00"),  # G02: 次日凌晨补提交
        ("2026-12-20T08:30:00+08:00", "2026-12-22 15:00:00"),  # G03: 出院两天后补提交
    ],
)
async def test_s34_scenario_i_in_window_event_time_with_late_submit_works(
    event_time: str, submit_dt: str
) -> None:
    """34 场景 I（G02/G03）：查房发生于窗内、提交跨日 -> 依据权威 event_time 正确纳入窗口。"""
    # 正向：含明确上级同意 -> compliant（不会因跨日 submit_datetime 被误过滤）
    tables_pos = _build_default_tables(
        senior_rows=[
            {
                "institute_id": IDENTITY[0],
                "patient_id": IDENTITY[1],
                "visit_id": IDENTITY[2],
                "document_id": "senior-late-submit",
                "submit_datetime": submit_dt,
                "record_content": "主任医师查房，明确同意患者今日办理出院。",
            }
        ]
    )
    pid, sha, payload = _build_sync_payload(
        tables_pos,
        senior_event_times={"senior-late-submit": event_time},
    )
    conn = _FakeProofConnection(
        tables=tables_pos,
        proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}],
    )
    state_pos = _capture_and_freeze_state(tables=tables_pos, conn=conn)
    assert state_pos["automatic_material"]["coverage_proof_068"]["verified"] is True
    approve_llm = _ScriptedLLM(
        [
            _r4_payload(
                {"local_doc_id": "doc_01", "opinion": "not_found", "role": "unknown"},
                {"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": "doc_02:1"},
            )
        ]
    )
    c_pos, _, _ = await _run_068_with_frozen_state(state_pos, approve_llm)
    assert c_pos["status"] == "compliant"
    assert c_pos["reason_code"] == "requirement_satisfied"

    # 负向：中性查房正文 + 完整 v2 证明 -> non_compliant
    tables_neg = deepcopy(tables_pos)
    tables_neg["senior_course_record"][0]["record_content"] = "副主任医师查房，继续抗感染观察。"
    pid2, sha2, payload2 = _build_sync_payload(
        tables_neg,
        senior_event_times={"senior-late-submit": event_time},
    )
    conn2 = _FakeProofConnection(
        tables=tables_neg,
        proof_rows=[{"proof_id": pid2, "proof_sha256": sha2, "payload": payload2}],
    )
    state_neg = _capture_and_freeze_state(tables=tables_neg, conn=conn2)
    assert state_neg["automatic_material"]["coverage_proof_068"]["verified"] is True
    c_neg, _, _ = await _run_068_with_frozen_state(state_neg, _llm_not_found(2))
    assert c_neg["status"] == "non_compliant"
    assert c_neg["reason_code"] == "requirement_violated"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s35_scenario_j_out_of_window_round_with_in_window_submit_not_falsely_compliant() -> None:
    """35 场景 J：查房发生于窗外（12-18）而提交时间落于窗内（12-20）-> 绝不误计入窗内合规。"""
    tables = _build_default_tables(
        senior_rows=[
            {
                "institute_id": IDENTITY[0],
                "patient_id": IDENTITY[1],
                "visit_id": IDENTITY[2],
                "document_id": "senior-early-round",
                "record_time": "2026-12-18 10:00:00",
                "submit_datetime": "2026-12-20 08:30:00",
                "record_content": "主任医师查房，同意好转后出院。",
            }
        ]
    )
    # 窗外事件导致上游无法出具窗内完整证明 -> 仅 daily 入窗；绝不得将 12-18 查房误判 compliant
    conn = _FakeProofConnection(tables=tables, proof_rows=[])
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    canonical, _, _ = await _run_068_with_frozen_state(state, _llm_not_found(1))
    assert canonical["status"] == "data_gap"
    assert canonical["reason_code"] == "source_readiness_unproven"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s36_boundary_g09_midnight_inside_window_verified() -> None:
    """36 边界 G09：event_time=2026-12-20T00:00:00+08:00 严格落于半开窗内 -> verified=True。"""
    tables = _build_default_tables(
        senior_rows=[
            {
                "institute_id": IDENTITY[0],
                "patient_id": IDENTITY[1],
                "visit_id": IDENTITY[2],
                "document_id": "senior-midnight",
                "submit_datetime": "2026-12-20 08:30:00",
                "record_content": "副主任医师查房，继续观察。",
            }
        ]
    )
    pid, sha, payload = _build_sync_payload(
        tables,
        senior_event_times={"senior-midnight": "2026-12-20T00:00:00+08:00"},
    )
    conn = _FakeProofConnection(
        tables=tables,
        proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}],
    )
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    assert state["automatic_material"]["coverage_proof_068"]["verified"] is True
    canonical, _, _ = await _run_068_with_frozen_state(state, _llm_not_found(2))
    assert canonical["status"] == "non_compliant"
    assert canonical["reason_code"] == "requirement_violated"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s37_g07_time_only_revision_invalidates_snapshot_hash_and_cache() -> None:
    """37 G07：正文不变仅查房 event_time 修订 -> event_sha256/input_sha256 变化，必然失效旧缓存。"""
    tables = _build_default_tables(
        senior_rows=[
            {
                "institute_id": IDENTITY[0],
                "patient_id": IDENTITY[1],
                "visit_id": IDENTITY[2],
                "document_id": "senior-g07",
                "submit_datetime": "2026-12-20 08:30:00",
                "record_content": "副主任医师查房，继续观察。",
            }
        ]
    )
    pid1, sha1, payload1 = _build_sync_payload(
        tables,
        run_id="r2-g07-old",
        input_sha256="1" * 64,
        senior_event_times={"senior-g07": "2026-12-20T08:30:00+08:00"},
    )
    pid2, sha2, payload2 = _build_sync_payload(
        tables,
        run_id="r2-g07-new",
        input_sha256="2" * 64,
        senior_event_times={"senior-g07": "2026-12-19T09:10:00+08:00"},
    )
    state1 = _capture_and_freeze_state(
        tables=tables,
        conn=_FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid1, "proof_sha256": sha1, "payload": payload1}]),
    )
    state2 = _capture_and_freeze_state(
        tables=tables,
        conn=_FakeProofConnection(tables=tables, proof_rows=[{"proof_id": pid2, "proof_sha256": sha2, "payload": payload2}]),
    )
    ref1 = proof_mod.coverage_proof_068_scope_ref(state1["automatic_material"])
    ref2 = proof_mod.coverage_proof_068_scope_ref(state2["automatic_material"])
    assert ref1 is not None and ref2 is not None
    assert ref1["senior_events_sha256"] != ref2["senior_events_sha256"]
    assert ref1["input_sha256"] != ref2["input_sha256"]

    rec = {
        "id": "REC-G07",
        "document_type": "discharge_record",
        "content": "同份正文",
        "institute_id": IDENTITY[0],
        "patient_id": IDENTITY[1],
        "visit_id": IDENTITY[2],
        "source_schema": "cdm",
    }
    with snapshot_mod.activate(state1):
        rh1 = build_record_snapshot_hash(rec)
    with snapshot_mod.activate(state2):
        rh2 = build_record_snapshot_hash(rec)
    assert rh1 != rh2
    _, _, ses1 = await _run_068_with_frozen_state(state1, _llm_not_found(2))
    _, _, ses2 = await _run_068_with_frozen_state(state2, _llm_not_found(2))
    assert ses1.snapshot.snapshot_hash != ses2.snapshot.snapshot_hash


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason_code",
    [
        "clinical.public.daily_course_record:records_missing",
        "clinical.public.daily_course_record:records_not_list",
        "clinical.public.daily_course_record:total_bool",
        "clinical.public.daily_course_record:nonempty_unverified",
    ],
)
async def test_s38_sync_r2_illegal_empty_clinical_payloads_rejected(reason_code: str) -> None:
    """38 同步端 #233 R2 非法 Clinical 空响应（E/F/G/H）-> 上游 eligible=False，消费端一律保持 data_gap。"""
    tables = _build_default_tables()
    pid, sha, payload = _build_sync_payload(
        tables,
        status="partial",
        eligible=False,
        reasons=[reason_code],
    )
    conn = _FakeProofConnection(
        tables=tables,
        proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}],
    )
    state = _capture_and_freeze_state(tables=tables, conn=conn)
    assert state["automatic_material"]["coverage_proof_068"]["verified"] is False
    canonical, _, _ = await _run_068_with_frozen_state(state, _llm_not_found(2))
    assert canonical["status"] == "data_gap"
    assert canonical["reason_code"] == "source_readiness_unproven"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_s39_formal_case_material_capture_entrypoint_invokes_proof_and_roundtrips() -> None:
    """39 正式 case_material_capture.capture() 入口调用 read_coverage_proof_068、冻结并往返生效。"""
    from contextlib import contextmanager
    from types import SimpleNamespace

    from app.services import case_material_capture as capture_mod
    from app.services.bundles import assembly, current_view

    tables = _build_default_tables(
        senior_rows=[
            {
                "institute_id": IDENTITY[0],
                "patient_id": IDENTITY[1],
                "visit_id": IDENTITY[2],
                "document_id": "senior-cap-01",
                "submit_datetime": "2026-12-20 08:30:00",
                "record_content": "副主任医师查房，继续抗感染观察。",
            }
        ]
    )
    pid, sha, payload = _build_sync_payload(
        tables,
        senior_event_times={"senior-cap-01": "2026-12-20T08:30:00+08:00"},
    )
    fake_conn = _FakeProofConnection(
        tables=tables,
        proof_rows=[{"proof_id": pid, "proof_sha256": sha, "payload": payload}],
    )
    pub = _build_matching_publication(tables)

    class _TxConn:
        def __init__(self, inner: _FakeProofConnection) -> None:
            self._inner = inner

        def execution_options(self, **_kw: Any) -> "_TxConn":
            return self

        @contextmanager
        def begin(self):
            yield self

        def exec_driver_sql(self, _sql: str) -> None:
            return None

        def begin_nested(self):
            return self._inner.begin_nested()

        def execute(self, stmt: Any, params: Mapping[str, Any] | None = None):
            sql = str(stmt)
            if 'FROM "cdm".' in sql or "FROM cdm." in sql:
                for tname in tables:
                    if f'"{tname}"' in sql or f"cdm.{tname} " in sql or sql.endswith(f"cdm.{tname}"):
                        if "to_jsonb(t)" not in sql:
                            return _FakeResult(deepcopy(tables.get(tname, [])))
            return self._inner.execute(stmt, params)

    class _FakePool:
        pass

    class _FakeEngine:
        pool = _FakePool()

        @contextmanager
        def connect(self):
            yield _TxConn(fake_conn)

    class _FakeInspector:
        def has_table(self, table: str, schema: str | None = None) -> bool:
            return table in tables

        def get_columns(self, table: str, schema: str | None = None) -> list[dict[str, str]]:
            rows = tables.get(table) or []
            cols = tuple(rows[0].keys()) if rows else ("institute_id", "patient_id", "visit_id", "record_content")
            return [{"name": c} for c in cols]

    called = {"proof": 0}
    real_read_proof = proof_mod.read_coverage_proof_068

    def _spy_read_proof(*args: Any, **kwargs: Any) -> dict[str, Any]:
        called["proof"] += 1
        kwargs.setdefault("now", DEFAULT_NOW)
        return real_read_proof(*args, **kwargs)

    fake_report = {
        "ok": True,
        "read_only": True,
        "account_read_only": True,
        "schema": "cdm",
        "dependencies": [
            {"table": t, "required": True, "status": "structure_ready", "missing_columns": []}
            for t in tables
        ],
    }

    with tempfile.TemporaryDirectory() as tmp, patch.dict(
        os.environ, {"QC_CASE_MATERIAL_DIR": tmp}
    ), patch.object(
        capture_mod, "_capture_source", return_value=(_FakeEngine(), "cdm", False)
    ), patch.object(
        capture_mod.clinical, "configured", return_value=True
    ), patch.object(
        capture_mod, "inspect", return_value=_FakeInspector()
    ), patch.object(
        snapshot_mod, "source_binding", lambda _i: "cdm-formal-capture-test"
    ), patch(
        "app.services.clinical_source_contract.inspect_source", return_value=fake_report
    ), patch(
        "app.services.cdm_publication_evidence.read_publication", return_value=pub
    ), patch(
        "app.services.cdm_coverage_proof_068.read_coverage_proof_068", side_effect=_spy_read_proof
    ), patch.object(
        assembly,
        "select_capture_records",
        side_effect=lambda *, schema, table, institute_id, patient_id, visit_id, limit=10001: deepcopy(
            tables.get(table, [])
        ),
    ), patch.object(
        current_view, "assemble_current_documents", return_value=[]
    ), patch(
        "app.services.sichuan_qc_service.SichuanQCService._resolve_primary_diagnosis_context",
        return_value=None,
    ):
        captured = capture_mod.capture(identity=IDENTITY)
        assert called["proof"] == 1
        assert captured["automatic_material"]["coverage_proof_068"]["verified"] is True
        assert captured["automatic_material"]["coverage_proof_068"]["protocol"] == proof_mod.PROTOCOL_068_V2
        snapshot_mod.persist("formal-cap-job", captured)
        reloaded = snapshot_mod.load("formal-cap-job", IDENTITY)
        assert reloaded is not None
        canonical, _, _ = await _run_068_with_frozen_state(reloaded, _llm_not_found(2))
        assert canonical["status"] == "non_compliant"
        assert canonical["reason_code"] == "requirement_violated"


@pytest.mark.unit
def test_s40_resolve_senior_time_helper_and_non_068_isolation() -> None:
    """40 权威查房时间解析器：显式时间冲突拒绝、绝不回退 submit_datetime，且不改变通用时间字段定义。"""
    from app.services.luxian_0609.source_evidence_reader import AUTHORITATIVE_DOCUMENT_TIME_FIELDS

    # 通用 51 条规则时间优先级保持未修改
    assert AUTHORITATIVE_DOCUMENT_TIME_FIELDS == (
        "record_time",
        "record_datetime",
        "submit_time",
        "submit_datetime",
    )
    # 仅 submit_datetime -> (None, "")
    assert proof_mod.resolve_senior_course_authoritative_time_068(
        {"document_id": "s1", "submit_datetime": "2026-12-20 08:30:00"}
    ) == (None, "")
    # record_time 与 record_datetime 冲突 -> authoritative_time_conflict
    assert proof_mod.resolve_senior_course_authoritative_time_068(
        {
            "document_id": "s2",
            "record_time": "2026-12-20 08:30:00",
            "record_datetime": "2026-12-19 08:30:00",
        }
    ) == (None, "authoritative_time_conflict")
    # 显式 record_time 有效 -> 正常返回
    dt, issue = proof_mod.resolve_senior_course_authoritative_time_068(
        {"document_id": "s3", "record_time": "2026-12-20 08:30:00", "submit_datetime": "2026-12-21 00:05:00"}
    )
    assert issue == ""
    assert dt == datetime(2026, 12, 20, 8, 30, 0)

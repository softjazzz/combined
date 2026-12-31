"""MEDQC-RUNNING-QC-PRODUCTION-ADAPTER-01 独立在院数据源只读适配器与隔离边界定向回归测试。

纯离线隔离测试（零真实模型调用，零生产库连接），验证：
1. InpatientRosterAdapter 配置护栏（禁止业务库/出院库、强只读、passfile 校验、+08:00 午夜强约束）；
2. READ_CONTRACT.md 封存快照验真（SHA-256、batch_id、cutoff、observed_at、无行=不可用而非零患者、
   仅消费 rows 严禁消费 observation_only、trial_only/official_eligible 严格阻断正式统计）；
3. running_qc.load_running_case A/B/AB 来源与时间资格分离、无时刻正文 content_only_materials、
   clinical/cache partial 覆盖分离；
4. 工作台/统计/手动复查/每日调度/Worker 全链路统一使用独立在院 source_id，数据源不可用时明确提示
   且严禁静默回退出院 CDM；
5. 分片准入 + 分片 Worker 执行 + 单病例异常隔离 + 070/071 落账与终末出院源完全解耦。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest

from app.routers import running_qc_analytics as analytics_router
from app.routers import running_qc_workspace as workspace_router
from app.services import clinical_sources
from app.services.case_identity import CaseRef
from app.services.daily_qc.service import BatchAdmission
from app.services.running_qc import load_running_case
from app.services.running_qc_inpatient_adapter import (
    DEFAULT_INPATIENT_DATABASE,
    DEFAULT_INPATIENT_SOURCE_ID,
    InpatientRosterAdapter,
    InpatientRosterAdapterConfig,
    InpatientRosterConfigurationError,
    InpatientRosterCutoffError,
    InpatientRosterIntegrityError,
    InpatientRosterUnavailableError,
    canonical_json,
    parse_hospital_midnight,
    set_registered_inpatient_roster_adapter,
    sha256_hex,
)
from app.services.running_qc_scheduled_pipeline import plan_running_hospital_shards
from app.services.running_qc_worker_adapter import (
    INPATIENT_SOURCE_MODE,
    collect_inpatient_roster_admission_records,
    execute_inpatient_roster_running_shard,
    is_inpatient_roster_job_filters,
)
from tests.unit.test_running_qc_r3_architecture_consistency import (
    RULES_3,
    _make_item,
    _setup_isolated_app,
)

SHANGHAI = timezone(timedelta(hours=8))


def _make_contract_snapshot(
    *,
    day: str = "2026-12-30",
    rows: list[dict[str, Any]] | None = None,
    observation_only: list[dict[str, Any]] | None = None,
    batch_id: str | None = None,
    source_id: str = DEFAULT_INPATIENT_SOURCE_ID,
    trial_only: bool = True,
    official_eligible: bool = False,
    observed_offset_minutes: int = -5,
) -> tuple[str, datetime, datetime, str, dict[str, Any]]:
    cutoff = datetime.fromisoformat(f"{day}T00:00:00+08:00")
    observed = cutoff + timedelta(minutes=observed_offset_minutes)
    bid = batch_id or str(uuid4())
    snap: dict[str, Any] = {
        "contract": "clinical_roster_v1",
        "source_id": source_id,
        "batch_id": bid,
        "trial_only": trial_only,
        "official_eligible": official_eligible,
        "as_of": cutoff.isoformat(timespec="seconds"),
        "observed_at": observed.isoformat(),
        "observation_only": list(observation_only or []),
        "rows": list(rows or []),
    }
    digest = sha256_hex(canonical_json(snap))
    return bid, cutoff, observed, digest, snap


def _make_contract_row(
    *,
    inst: str = "HOSP_A",
    pid: str = "P001",
    vid: str = "V001",
    day: str = "2026-12-30",
    status: str = "HIGH",
    basis_type: str = "AB",
    department: str = "心血管内科",
    attending_doctor: str = "张明医生",
    content_only: bool = False,
    verified_inpatient: bool = False,
    official_eligible: bool = False,
) -> dict[str, Any]:
    cutoff = f"{day}T00:00:00+08:00"
    admit_time = "2026-12-27T09:00:00+08:00"
    native = [inst, pid, vid]
    materials: list[dict[str, Any]] = []
    content_only_materials: list[dict[str, Any]] = []

    if basis_type in {"A", "AB"}:
        doc_payload = {
            "institute_id": inst,
            "patient_id": pid,
            "visit_id": vid,
            "document_id": f"ADM-{vid}",
            "document_status": "有效",
            "record_content": "患者因胸闷3天入院，查体生命体征平稳，主诉及现病史完整。",
        }
        if content_only:
            content_only_materials.append(
                {
                    "source": "clinical",
                    "kind": "admission_record",
                    "key": f"admission_record/ADM-{vid}",
                    "native": native,
                    "seen": "2026-12-27T09:05:00.123456+08:00",
                    "at": None,
                    "modified_at": "2026-12-27T09:05:00.123456+08:00",
                    "state": "active",
                    "version": sha256_hex(canonical_json(doc_payload)),
                    "data": doc_payload,
                }
            )
        else:
            materials.append(
                {
                    "source": "clinical",
                    "kind": "admission_record",
                    "key": f"admission_record/ADM-{vid}",
                    "native": native,
                    "seen": "2026-12-27T09:05:00+08:00",
                    "at": admit_time,
                    "modified_at": "2026-12-27T09:05:00+08:00",
                    "state": "active",
                    "version": sha256_hex(canonical_json(doc_payload)),
                    "data": doc_payload,
                }
            )

    sources = (["admission_record"] if basis_type in {"A", "AB"} else []) + (
        ["inpat_registration"] if basis_type in {"B", "AB"} else []
    )
    time_source = (
        []
        if content_only
        else (["inpat_registration"] if basis_type == "B" else ["admission_record"] if basis_type == "A" else ["admission_record", "inpat_registration"])
    )
    time_trusted = not content_only
    return {
        "institute_id": inst,
        "patient_id": pid,
        "visit_id": vid,
        "native": native,
        "checked_at": cutoff,
        "status": status,
        "reasons": ["synthetic_inpatient"],
        "verified_inpatient": verified_inpatient,
        "official_eligible": official_eligible,
        "admission_at": None if content_only else admit_time,
        "admission_precision": "unknown" if content_only else "second",
        "admission_basis": {
            "type": basis_type if sources else "none",
            "sources": sources,
            "time_source": time_source,
            "time_trusted": time_trusted,
            "eligible": bool(sources) and status in {"HIGH", "VERIFIED", "NEW"},
        },
        "content_eligible": True,
        "time_eligible": time_trusted,
        "content_only_materials": content_only_materials,
        "excluded": [],
        "department": department,
        "department_confidence": "document_hint" if department else "unknown",
        "attending_doctor": attending_doctor,
        "materials": materials,
        "coverage": {
            "clinical": {
                "last_seen": "2026-12-29T23:50:00+08:00",
                "through": None,
                "completeness": "partial",
                "complete_sources": [],
            },
            "cache": {
                "completeness": "partial",
                "through": None,
                "complete_sources": [],
            },
        },
    }


class _FakeResult:
    def __init__(self, row: tuple[Any, ...] | None) -> None:
        self._row = row

    def first(self) -> tuple[Any, ...] | None:
        return self._row


class _FakeConn:
    def __init__(
        self,
        *,
        identity_row: tuple[Any, ...],
        frozen_by_cutoff: dict[datetime, tuple[Any, ...]],
        raise_on_query: Exception | None = None,
    ) -> None:
        self._identity_row = identity_row
        self._frozen_by_cutoff = frozen_by_cutoff
        self._raise_on_query = raise_on_query
        self.executed_sql: list[str] = []

    @contextmanager
    def begin(self):
        yield self

    def execute(self, stmt: Any, params: dict[str, Any] | None = None):
        sql_text = str(stmt)
        self.executed_sql.append(sql_text)
        if "current_database()" in sql_text:
            return _FakeResult(self._identity_row)
        if self._raise_on_query is not None:
            raise self._raise_on_query
        assert "FROM ward.clinical_roster_v1" in sql_text
        cutoff = (params or {}).get("cutoff")
        return _FakeResult(self._frozen_by_cutoff.get(cutoff))


class _FakeEngine:
    def __init__(
        self,
        *,
        db_name: str = DEFAULT_INPATIENT_DATABASE,
        read_only: str = "on",
        frozen_by_cutoff: dict[datetime, tuple[Any, ...]] | None = None,
        raise_on_query: Exception | None = None,
    ) -> None:
        self.identity_row = (db_name, "16399", "127.0.0.1", 63583, "medqc_running_reader", read_only)
        self.frozen_by_cutoff = dict(frozen_by_cutoff or {})
        self.raise_on_query = raise_on_query
        self.connections: list[_FakeConn] = []

    @contextmanager
    def connect(self):
        conn = _FakeConn(
            identity_row=self.identity_row,
            frozen_by_cutoff=self.frozen_by_cutoff,
            raise_on_query=self.raise_on_query,
        )
        self.connections.append(conn)
        yield conn

    def dispose(self) -> None:
        return None


def test_inpatient_adapter_config_and_midnight_guardrails(tmp_path):
    """配置校验拒绝业务库/出院库、内联口令+passfile 混用，并严格限定北京时间午夜。"""
    # 拒绝出院 CDM / 业务库名
    for forbidden in ("medqc", "medqc_sync_cdm", "postgres"):
        cfg = InpatientRosterAdapterConfig(
            enabled=True,
            database_url=f"postgresql+psycopg2://ro@127.0.0.1:5432/{forbidden}",
            expected_database=forbidden,
        )
        with pytest.raises(InpatientRosterConfigurationError):
            InpatientRosterAdapter(cfg)

    # 配置 passfile 时禁止内联口令
    pf = tmp_path / "inpatient.pgpass"
    pf.write_text("127.0.0.1:5432:medqc_inpatient_cdm:ro:secret\n", encoding="utf-8")
    cfg_inline = InpatientRosterAdapterConfig(
        enabled=True,
        database_url="postgresql+psycopg2://ro:inline_secret@127.0.0.1:5432/medqc_inpatient_cdm",
        pgpassfile=str(pf),
    )
    with pytest.raises(InpatientRosterConfigurationError):
        InpatientRosterAdapter(cfg_inline)

    # 午夜校验：接受 +08:00 午夜，拒绝非午夜、无时区、含亚秒
    ok_mid = parse_hospital_midnight("2026-12-30T00:00:00+08:00")
    assert ok_mid == datetime(2026, 12, 30, 0, 0, 0, tzinfo=SHANGHAI)
    for bad in (
        "2026-12-30T02:00:00+08:00",
        "2026-12-30T00:00:00",
        "2026-12-30T00:00:00.000001+08:00",
        "2026-12-30T00:00:00+00:00",
    ):
        with pytest.raises(InpatientRosterCutoffError):
            parse_hospital_midnight(bad)


def test_inpatient_adapter_read_contract_integrity_and_isolation():
    """验证 ward.clinical_roster_v1 唯一午夜查询、无行=不可用、SHA-256 验真、只消费 rows 与只读核验。"""
    row_ab = _make_contract_row(pid="P001", vid="V001", basis_type="AB")
    obs_only = [{"native": ["HOSP_A", "P999", "V999"], "status": "C2", "reasons": ["missing_admission_basis"]}]
    bid, cutoff, observed, digest, snap = _make_contract_snapshot(
        day="2026-12-30",
        rows=[row_ab],
        observation_only=obs_only,
    )
    cfg = InpatientRosterAdapterConfig(enabled=True, expected_database=DEFAULT_INPATIENT_DATABASE)

    # 1. 正常验真读取：只消费 rows，不混入 observation_only，保留 batch_id/sha256/trial_only/official_eligible
    eng = _FakeEngine(frozen_by_cutoff={cutoff: (bid, cutoff, observed, digest, snap)})
    adapter = InpatientRosterAdapter(cfg, engine=eng)
    result = adapter("ignored_source", None, evaluation_cutoff="2026-12-30T00:00:00+08:00")
    assert result["batch_id"] == bid
    assert result["sha256"] == digest
    assert result["trial_only"] is True
    assert result["official_eligible"] is False
    assert result["observation_only_count"] == 1
    assert "observation_only" not in result
    assert len(result["rows"]) == 1
    assert result["rows"][0]["patient_id"] == "P001"
    assert result["rows"][0]["is_trial"] is True
    assert result["rows"][0]["verified_inpatient"] is False

    # 2. 无封存行 -> InpatientRosterUnavailableError（绝不当作零患者）
    with pytest.raises(InpatientRosterUnavailableError) as exc_missing:
        adapter.read_frozen_snapshot("2026-12-31T00:00:00+08:00")
    assert exc_missing.value.code == "inpatient_roster_no_frozen_snapshot"

    # 3. SHA-256 篡改 -> InpatientRosterIntegrityError
    tampered = dict(snap, rows=[])
    eng_tampered = _FakeEngine(frozen_by_cutoff={cutoff: (bid, cutoff, observed, digest, tampered)})
    with pytest.raises(InpatientRosterIntegrityError) as exc_sha:
        InpatientRosterAdapter(cfg, engine=eng_tampered).read_frozen_snapshot(cutoff)
    assert exc_sha.value.code == "inpatient_roster_sha256_mismatch"

    # 4. 连到非只读会话或误连出院库 -> InpatientRosterConfigurationError
    eng_rw = _FakeEngine(read_only="off", frozen_by_cutoff={cutoff: (bid, cutoff, observed, digest, snap)})
    with pytest.raises(InpatientRosterConfigurationError):
        InpatientRosterAdapter(cfg, engine=eng_rw).read_frozen_snapshot(cutoff)

    eng_wrong_db = _FakeEngine(db_name="medqc_sync_cdm", frozen_by_cutoff={cutoff: (bid, cutoff, observed, digest, snap)})
    with pytest.raises(InpatientRosterConfigurationError):
        InpatientRosterAdapter(cfg, engine=eng_wrong_db).read_frozen_snapshot(cutoff)

    # 5. trial_only=true 下禁止夹带 VERIFIED 正式标记
    row_bad = _make_contract_row(pid="P002", vid="V002", status="VERIFIED", verified_inpatient=True)
    bid2, cutoff2, obs2, dig2, snap2 = _make_contract_snapshot(day="2026-12-30", rows=[row_bad], trial_only=True)
    eng_bad = _FakeEngine(frozen_by_cutoff={cutoff2: (bid2, cutoff2, obs2, dig2, snap2)})
    with pytest.raises(InpatientRosterIntegrityError) as exc_flag:
        InpatientRosterAdapter(cfg, engine=eng_bad).read_frozen_snapshot(cutoff2)
    assert exc_flag.value.code == "inpatient_roster_official_flag_conflict"


def test_running_qc_load_case_contract_basis_and_cache_coverage():
    """验证 A/B/AB 来源与时间资格分离、无时刻正文仅允许内容评价、cache partial 不伪造完整覆盖。"""
    r_a = _make_contract_row(pid="PA", vid="VA", basis_type="A")
    r_b = _make_contract_row(pid="PB", vid="VB", basis_type="B")
    r_ab = _make_contract_row(pid="PAB", vid="VAB", basis_type="AB")
    r_content = _make_contract_row(pid="PC", vid="VC", basis_type="A", content_only=True)
    _bid, _cut, _obs, _dig, snap = _make_contract_snapshot(rows=[r_a, r_b, r_ab, r_content])

    c_a = load_running_case(snap, CaseRef("HOSP_A", "PA", "VA"))
    assert c_a.admission_basis_type == "A"
    assert c_a.has_registration_source is False
    assert c_a.time_eligible is True
    assert c_a.is_trial is True
    assert c_a.is_source_complete("labtest_master") is False

    c_b = load_running_case(snap, CaseRef("HOSP_A", "PB", "VB"))
    assert c_b.admission_basis_type == "B"
    assert c_b.has_registration_source is True
    assert c_b.time_eligible is True

    c_ab = load_running_case(snap, CaseRef("HOSP_A", "PAB", "VAB"))
    assert c_ab.admission_basis_type == "AB"
    assert c_ab.has_registration_source is True

    c_content = load_running_case(snap, CaseRef("HOSP_A", "PC", "VC"))
    assert c_content.admission_basis_type == "A"
    assert c_content.content_eligible is True
    assert c_content.time_eligible is False
    assert c_content.admission is None
    assert "admission_record" in c_content.content_only_sources


def test_workspace_analytics_scheduler_no_discharge_fallback_when_inpatient_unavailable(monkeypatch):
    """独立在院数据源不可用时：工作台/统计显式标示不可用、手动复查与调度 503 拒诊、绝不回退出院 CDM。"""
    engine, factory, tracking, store, app, _box = _setup_isolated_app(monkeypatch)
    cdm_fallback_called = {"count": 0}

    def _forbid_cdm_fallback(*args, **kwargs):
        cdm_fallback_called["count"] += 1
        raise AssertionError("禁止静默回退出院 CDM！")

    monkeypatch.setattr(workspace_router, "_load_cdm_inpatients", _forbid_cdm_fallback)

    cfg = InpatientRosterAdapterConfig(enabled=True, expected_database=DEFAULT_INPATIENT_DATABASE)
    down_engine = _FakeEngine(raise_on_query=RuntimeError("pg_down"))
    down_adapter = InpatientRosterAdapter(cfg, engine=down_engine)
    app.state.running_roster_reader = down_adapter
    set_registered_inpatient_roster_adapter(down_adapter)

    try:
        with TestClient(app) as client:
            # 1. 工作台概览与列表：不得回退出院库、不得显示虚假正常，必须标明 source_unavailable=True
            ov = client.get(
                "/api/v1/qc/running/overview",
                params={"qc_date": "2026-12-30"},
                headers={"x-clinical-source": "independent_cdm"},
            )
            assert ov.status_code == 200
            ov_data = ov.json()["data"]
            assert ov_data["source_id"] == DEFAULT_INPATIENT_SOURCE_ID
            assert ov_data["source_unavailable"] is True
            assert ov_data["inpatient_source_status"] == "unavailable"
            assert ov_data["task_status"] == "source_unavailable"
            assert any("独立在院数据源" in w for w in ov_data["data_warnings"])

            recs = client.get("/api/v1/qc/running/records", params={"qc_date": "2026-12-30"})
            assert recs.status_code == 200
            assert recs.json()["data"]["source_unavailable"] is True
            assert cdm_fallback_called["count"] == 0

            # 2. 统计看板：同样显式标出数据源不可用，不误导为零异常
            dash = client.get(
                "/api/v1/qc/running/analytics/dashboard",
                params={"qc_date": "2026-12-30", "cohort_mode": "trial"},
            )
            assert dash.status_code == 200
            dash_data = dash.json()["data"]
            assert dash_data["scope"]["source_unavailable"] is True
            assert dash_data["scope"]["inpatient_source_status"] == "unavailable"

            # 3. 手动复查：fail-closed 503，绝不回退出院库
            man = client.post(
                "/api/v1/qc/running/jobs/manual",
                json={
                    "request_id": "req-down-503",
                    "record_refs": [{"institute_id": "HOSP_A", "patient_id": "P001", "visit_id": "V001"}],
                    "rule_ids": [RULES_3[2][0]],
                    "evaluation_cutoff": "2026-12-30T00:00:00+08:00",
                },
            )
            assert man.status_code == 503
            assert cdm_fallback_called["count"] == 0

        # 4. 每日凌晨调度可用性检查：只探测独立在院适配器 -> 503，绝不探测出院库
        admission = BatchAdmission(app.state.daily_qc_store)
        with pytest.raises(HTTPException) as exc_sched:
            admission.verify_running_source_availability(
                {"scope": "running", "institute_id": "HOSP_A"},
                running_as_of="2026-12-30T00:00:00+08:00",
            )
        assert exc_sched.value.status_code == 503
    finally:
        set_registered_inpatient_roster_adapter(None)
        engine.dispose()


@pytest.mark.asyncio
async def test_inpatient_sharded_admission_worker_and_clinical_source_isolation(monkeypatch):
    """验证独立在院数据源千例分片准入、Worker 单病例隔离执行、070/071 落账与 fixed_cdm 解耦。"""
    engine, factory, tracking, store, app, _box = _setup_isolated_app(monkeypatch)
    try:
        day = "2026-12-30"
        cutoff_iso = f"{day}T00:00:00+08:00"
        rows = [
            _make_contract_row(inst="HOSP_A", pid=f"P{i:04}", vid=f"V{i:04}", day=day, basis_type="AB")
            for i in range(1, 5)
        ] + [
            _make_contract_row(inst="HOSP_A", pid="PNEW", vid="VNEW", day=day, status="NEW", basis_type="B"),
        ]
        bid, cutoff, observed, digest, snap = _make_contract_snapshot(day=day, rows=rows)
        cfg = InpatientRosterAdapterConfig(enabled=True, expected_database=DEFAULT_INPATIENT_DATABASE)
        eng = _FakeEngine(frozen_by_cutoff={cutoff: (bid, cutoff, observed, digest, snap)})
        adapter = InpatientRosterAdapter(cfg, engine=eng)
        set_registered_inpatient_roster_adapter(adapter)

        # 1. fixed_cdm=True 时，独立在院任务不要求出院 CDM ordinary_snapshot / CDM_PGPASSFILE
        monkeypatch.setattr(clinical_sources, "fixed_cdm", lambda: True)
        inpatient_filters = {
            "inpatient_source_mode": INPATIENT_SOURCE_MODE,
            "daily_schedule": {"inpatient_source_mode": INPATIENT_SOURCE_MODE},
        }
        assert is_inpatient_roster_job_filters(inpatient_filters) is True
        src_snap = clinical_sources.new_task_source(inpatient_filters)
        assert src_snap["id"] == "legacy_pg"

        # 2. 准入与分片：NEW 被归入 blocked（仅观察），4 例 HIGH 按 shard_size=2 拆分为 2 个分片
        cands, blocked, meta = collect_inpatient_roster_admission_records(
            adapter,
            source_id=adapter.source_id,
            institute_id="HOSP_A",
            department=None,
            running_as_of=cutoff_iso,
        )
        assert len(cands) == 4
        assert len(blocked) == 1 and blocked[0]["patient_id"] == "PNEW"
        assert meta["inpatient_roster_batch_id"] == bid
        assert meta["inpatient_roster_sha256"] == digest

        plan = plan_running_hospital_shards(
            cands,
            shard_group_id="grp-r1",
            blocked_records=blocked,
            shard_size=2,
            evaluation_cutoff=cutoff_iso,
        )
        assert len(plan.shards) == 2
        assert plan.total_frozen_cases == 4

        # 3. 模拟两个分片任务执行（其中 V0003 单病例异常，其余 3 例正常），最终合并写入 070/071 试评队列
        class _MemWorkspace:
            def __init__(self) -> None:
                self.session_factory = factory
                self.jobs: dict[str, dict[str, Any]] = {}

            def update_batch_job_progress(self, **kwargs):
                return None

            def complete_batch_job(self, *, job_id, summary, items, failed_records, error_message=None, **kwargs):
                j = self.jobs[job_id]
                j["status"] = "completed"
                j["summary"] = summary
                j["items"] = items
                j["failed_records"] = failed_records
                j["error_message"] = error_message
                return True

            def fail_batch_job(self, *, job_id, summary, items, failed_records, error_message=None, **kwargs):
                j = self.jobs[job_id]
                j["status"] = "failed"
                j["summary"] = summary
                j["items"] = items
                j["failed_records"] = failed_records
                j["error_message"] = error_message
                return True

            def get_batch_job(self, job_id: str):
                return self.jobs.get(job_id)

        ws = _MemWorkspace()
        root_id = "job-shard-root"
        child_id = "job-shard-1"
        base_sched = {
            **meta,
            "run_id": "sched-run-r1",
            "shard_group_id": "grp-r1",
            "shard_total": 2,
            "shard_job_ids": [root_id, child_id],
            "trigger_mode": "scheduled",
            "institute_id": "HOSP_A",
            "qc_date": day,
            "running_as_of": cutoff_iso,
            "frozen_denominator_refs": cands,
            "blocked_cases": blocked,
        }
        ws.jobs[root_id] = {
            "id": root_id,
            "status": "running",
            "scope": "running",
            "child_job_ids": [child_id],
            "created_by": "u-admin",
            "filters": {
                "inpatient_source_mode": INPATIENT_SOURCE_MODE,
                "record_refs": [
                    {"institute_id": r["institute_id"], "patient_id": r["patient_id"], "visit_id": r["visit_id"]}
                    for r in plan.shards[0]
                ],
                "rule_ids": [RULES_3[2][0]],
                "daily_schedule": {**base_sched, "shard_index": 0},
            },
        }
        ws.jobs[child_id] = {
            "id": child_id,
            "status": "running",
            "scope": "running",
            "parent_job_id": root_id,
            "created_by": "u-admin",
            "filters": {
                "inpatient_source_mode": INPATIENT_SOURCE_MODE,
                "record_refs": [
                    {"institute_id": r["institute_id"], "patient_id": r["patient_id"], "visit_id": r["visit_id"]}
                    for r in plan.shards[1]
                ],
                "rule_ids": [RULES_3[2][0]],
                "daily_schedule": {**base_sched, "shard_index": 1, "root_job_id": root_id},
            },
        }

        async def _mock_eval(case, *, rule_ids, **kwargs):
            if case.ref.visit_id == "V0003":
                raise TimeoutError("synthetic single case timeout")
            state = "S02" if case.ref.visit_id == "V0001" else "S01"
            return {
                "results": [
                    _make_item(
                        inst=case.ref.institute_id,
                        pid=case.ref.patient_id,
                        vid=case.ref.visit_id,
                        rule_id=RULES_3[2][0],
                        rule_name=RULES_3[2][1],
                        source_doc=RULES_3[2][2],
                        state=state,
                        conclusion="模拟确定缺陷" if state == "S02" else "模拟合规",
                    )
                ],
                "usage": {"llm_call_count": 1, "total_tokens": 120},
                "cache_summary": {"hits": 0, "misses": 1},
            }

        res0 = await execute_inpatient_roster_running_shard(
            job_id=root_id,
            current_job=ws.jobs[root_id],
            workspace=ws,
            qc_service=object(),
            attempt_kwargs={},
            rule_ids=[RULES_3[2][0]],
            roster_reader=adapter,
            evaluate_case_fn=_mock_eval,
        )
        assert res0["completed_cases"] == 2
        assert res0["sync_result"]["reason"] == "shards_pending"

        res1 = await execute_inpatient_roster_running_shard(
            job_id=child_id,
            current_job=ws.jobs[child_id],
            workspace=ws,
            qc_service=object(),
            attempt_kwargs={},
            rule_ids=[RULES_3[2][0]],
            roster_reader=adapter,
            evaluate_case_fn=_mock_eval,
        )
        assert res1["execution_status"] == "partial_failed"
        assert res1["completed_cases"] == 1
        assert res1["failed_cases"] == 1
        assert res1["sync_result"]["persisted"] is True

        # 核实 070/071 落账严格进入 trial 隔离队列，绝不进入正式队列
        runs = tracking.list_daily_runs(source_id=adapter.source_id, institute_id="HOSP_A", qc_date=day)
        assert len(runs) == 1
        assert runs[0]["is_trial"] is True
        case_snaps = store.list_case_snapshots(run_ids=[runs[0]["id"]])
        assert len(case_snaps) == 4
        assert all(c["is_trial"] is True for c in case_snaps)
        status_by_vid = {c["visit_id"]: c["qc_execution_status"] for c in case_snaps}
        assert status_by_vid == {
            "V0001": "completed",
            "V0002": "completed",
            "V0003": "failed",
            "V0004": "completed",
        }
    finally:
        set_registered_inpatient_roster_adapter(None)
        engine.dispose()


def test_codex_pr295_microsecond_precision_future_1us_cross_patient_and_dsh_materials():
    """SUPPLEMENT-01 / Codex PR #295 永久回归：
    1. PostgreSQL 微秒级 seen/at/modified_at/observed_at（午夜前）正常通过且不误过滤材料；
    2. 午夜后 +1 微秒（00:00:00.000001+08:00）严禁被截断回午夜，适配器与执行器双重拒绝；
    3. 跨患者材料（native 或 data.patient_id 漂移）双重拒绝；
    4. DSH 上级查房与会诊无权威事件时刻（round_time/consultation_time 为空，仅 record_time 有值）
       通过 content_only_materials 可读正文，且绝不以 record_time 伪造权威事件时间。
    """
    day = "2031-01-05"
    cutoff = datetime.fromisoformat(f"{day}T00:00:00+08:00")
    cfg = InpatientRosterAdapterConfig(enabled=True, expected_database=DEFAULT_INPATIENT_DATABASE)

    # 1. 微秒精度（23:55:00.902988+08:00）正常通过，同时覆盖 DSH 无权威事件时间的上级查房与会诊
    row_us = _make_contract_row(inst="FRACTION", pid="1", vid="V", day=day, basis_type="A")
    row_us["materials"][0]["seen"] = "2031-01-04T23:50:00.902988+08:00"
    row_us["materials"][0]["at"] = "2031-01-04T18:00:00.123456+08:00"
    row_us["materials"][0]["modified_at"] = "2031-01-04T23:59:59.999999+08:00"
    row_us["admission_at"] = "2031-01-04T18:00:00.123456+08:00"
    row_us["admission_precision"] = "microsecond"
    senior_doc = {
        "institute_id": "FRACTION",
        "patient_id": "1",
        "visit_id": "V",
        "document_id": "doc-3",
        "document_status": "有效",
        "record_time": "2031-01-04T18:00:00+08:00",
        "round_time": None,
        "record_content": "上级医师查房正文：患者病情较前平稳。",
    }
    consult_doc = {
        "institute_id": "FRACTION",
        "patient_id": "1",
        "visit_id": "V",
        "document_id": "doc-2",
        "document_status": "有效",
        "record_time": "2031-01-04T18:00:00+08:00",
        "consultation_time": None,
        "record_content": "心内科会诊记录正文：建议完善心超。",
    }
    row_us["content_only_materials"] = [
        {
            "source": "clinical",
            "kind": "senior_course_record",
            "key": "senior_course_record/doc-3",
            "native": ["FRACTION", "1", "V"],
            "seen": "2031-01-04T23:50:00.902988+08:00",
            "at": None,
            "modified_at": "2031-01-04T18:00:00.902988+08:00",
            "state": "active",
            "version": sha256_hex(canonical_json(senior_doc)),
            "data": senior_doc,
        },
        {
            "source": "clinical",
            "kind": "consultation_record",
            "key": "consultation_record/doc-2",
            "native": ["FRACTION", "1", "V"],
            "seen": "2031-01-04T23:50:00.902988+08:00",
            "at": None,
            "modified_at": "2031-01-04T18:00:00.902988+08:00",
            "state": "active",
            "version": sha256_hex(canonical_json(consult_doc)),
            "data": consult_doc,
        },
    ]
    observed_us = datetime.fromisoformat("2031-01-04T23:55:00.902988+08:00")
    bid = str(uuid4())
    snap_us = {
        "contract": "clinical_roster_v1",
        "source_id": DEFAULT_INPATIENT_SOURCE_ID,
        "batch_id": bid,
        "trial_only": True,
        "official_eligible": False,
        "as_of": cutoff.isoformat(timespec="seconds"),
        "observed_at": observed_us.isoformat(),
        "observation_only": [],
        "rows": [row_us],
    }
    dig_us = sha256_hex(canonical_json(snap_us))
    eng_us = _FakeEngine(frozen_by_cutoff={cutoff: (bid, cutoff, observed_us, dig_us, snap_us)})
    verified = InpatientRosterAdapter(cfg, engine=eng_us).read_frozen_snapshot(cutoff)
    assert len(verified["rows"]) == 1

    loaded = load_running_case(verified, CaseRef("FRACTION", "1", "V"))
    assert loaded.status == "HIGH"
    assert loaded.time_eligible is True
    assert loaded.admission is not None and loaded.admission.microsecond == 123456
    assert len(loaded.documents["admission_record"]) == 1

    # 核对 DSH 上级查房与会诊正文可读且绝不擅自以 record_time 伪造 round_time / consultation_time
    senior_snap = loaded.read(
        source_key="senior_course_record",
        institute_id="FRACTION",
        patient_id="1",
        visit_id="V",
        source_schema=None,
    )
    assert len(senior_snap.rows) == 1
    assert senior_snap.rows[0].get("round_time") is None
    assert "上级医师查房正文" in str(senior_snap.rows[0].get("record_content") or "")

    consult_snap = loaded.read(
        source_key="consultation_record",
        institute_id="FRACTION",
        patient_id="1",
        visit_id="V",
        source_schema=None,
    )
    assert len(consult_snap.rows) == 1
    assert consult_snap.rows[0].get("consultation_time") is None
    assert "心内科会诊记录正文" in str(consult_snap.rows[0].get("record_content") or "")

    # 2. 午夜后 +1 微秒（2031-01-05T00:00:00.000001+08:00）：适配器与 load_running_case 双重拒绝
    row_future = _make_contract_row(inst="FRACTION", pid="2", vid="V", day=day, basis_type="A")
    row_future["materials"][0]["seen"] = "2031-01-05T00:00:00.000001+08:00"
    bid_f, cut_f, obs_f, dig_f, snap_f = _make_contract_snapshot(day=day, rows=[row_future])
    eng_f = _FakeEngine(frozen_by_cutoff={cut_f: (bid_f, cut_f, obs_f, dig_f, snap_f)})
    with pytest.raises(InpatientRosterIntegrityError) as exc_future:
        InpatientRosterAdapter(cfg, engine=eng_f).read_frozen_snapshot(cut_f)
    assert exc_future.value.code == "inpatient_roster_future_material"
    with pytest.raises(ValueError, match="invalid frozen material"):
        load_running_case(snap_f, CaseRef("FRACTION", "2", "V"))

    # 3. 跨患者串用材料（patient 11 的会诊文书 data.patient_id 与 row 12 不一致）：双重拒绝
    row_cross = _make_contract_row(inst="WHOLE", pid="12", vid="V", day=day, basis_type="A")
    row_cross["materials"].append(
        {
            "source": "clinical",
            "kind": "consultation_record",
            "key": "consultation_record/same-doc",
            "native": ["WHOLE", "12", "V"],
            "seen": "2031-01-04T23:50:00.100000+08:00",
            "at": "2031-01-04T23:00:00+08:00",
            "modified_at": "2031-01-04T23:00:00+08:00",
            "state": "active",
            "version": "v1",
            "data": {
                "institute_id": "WHOLE",
                "patient_id": "11",
                "visit_id": "V",
                "document_id": "same-doc",
                "record_content": "合成病历11专属会诊证明",
            },
        }
    )
    bid_c, cut_c, obs_c, dig_c, snap_c = _make_contract_snapshot(day=day, rows=[row_cross])
    eng_c = _FakeEngine(frozen_by_cutoff={cut_c: (bid_c, cut_c, obs_c, dig_c, snap_c)})
    with pytest.raises(InpatientRosterIntegrityError) as exc_cross:
        InpatientRosterAdapter(cfg, engine=eng_c).read_frozen_snapshot(cut_c)
    assert exc_cross.value.code == "inpatient_roster_cross_patient_material"
    with pytest.raises(ValueError, match="document identity mismatch"):
        load_running_case(snap_c, CaseRef("WHOLE", "12", "V"))


@pytest.mark.parametrize("content_only", [False, True])
@pytest.mark.parametrize(
    "fault, error",
    [
        ("missing_parent", "invalid_document_id"),
        ("wrong_key", "document_id_mismatch"),
        ("unknown_source", "invalid_diagnoses"),
        ("missing_observation", "missing_timestamp"),
        ("naive_observation", "naive_timestamp"),
        ("future_observation", "future_material"),
    ],
)
def test_r3_diagnosis_proof_required_at_both_entry_points(content_only, fault, error):
    row = _make_contract_row(basis_type="A", content_only=content_only)
    material = row["content_only_materials" if content_only else "materials"][0]
    data = material["data"]
    bid, cutoff, observed, _, snap = _make_contract_snapshot(rows=[row])
    snap["guard_revision"] = 3
    dx = {
        "source_table": "admission_record_diagnosis",
        "diagnosis_id": "dx1",
        "diagnosis_name": "合成诊断",
        "observed_at": cutoff.isoformat(),
    }
    data["diagnoses"] = [dx]
    ref = CaseRef(*row["native"])
    cfg = InpatientRosterAdapterConfig(enabled=True, expected_database=DEFAULT_INPATIENT_DATABASE)

    def read_frozen():
        material["version"] = sha256_hex(canonical_json(data))
        digest = sha256_hex(canonical_json(snap))
        eng = _FakeEngine(frozen_by_cutoff={cutoff: (bid, cutoff, observed, digest, snap)})
        return InpatientRosterAdapter(cfg, engine=eng).read_frozen_snapshot(cutoff)

    # 子项独立观察到午夜整点仍可用，不能借父文书的 seen 证明可见性。
    control = load_running_case(read_frozen(), ref)
    assert control.documents["admission_record_diagnosis"][0]["document_id"] == data["document_id"]
    if fault == "missing_parent":
        del data["document_id"]
        dx["document_id"] = "another-document"
    elif fault == "wrong_key":
        material["key"] = "unrelated/ADM-V001"
    elif fault == "unknown_source":
        dx["source_table"] = "unrelated_table"
    elif fault == "missing_observation":
        del dx["observed_at"]
    elif fault == "naive_observation":
        dx["observed_at"] = observed.replace(tzinfo=None).isoformat()
    elif fault == "future_observation":
        dx["observed_at"] = (cutoff + timedelta(microseconds=1)).isoformat()

    with pytest.raises(InpatientRosterIntegrityError) as exc:
        read_frozen()
    assert exc.value.code == f"inpatient_roster_{error}"
    with pytest.raises(ValueError):
        load_running_case(snap, ref)


def test_r3_structured_admission_multidoc_diagnoses_and_content_only_isolation():
    """R3 永久回归：结构化入院章节/独立诊断、Save/NULL 原始态、部分缺项、多文书隔离与无时刻查房/会诊分流。"""
    from copy import deepcopy

    day = "2031-02-02"
    cutoff = f"{day}T00:00:00+08:00"
    cutoff_dt = datetime.fromisoformat(cutoff)
    observed = "2031-02-01T23:48:00.000321+08:00"
    observed_dt = datetime.fromisoformat(observed)
    cfg = InpatientRosterAdapterConfig(
        enabled=True,
        database_url="postgresql+psycopg2://ro_user@127.0.0.1:5432/medqc_inpatient_cdm",
        expected_database="medqc_inpatient_cdm",
    )

    row_multi = {
        "institute_id": "R3",
        "patient_id": "1",
        "visit_id": "V",
        "native": ["R3", "1", "V"],
        "status": "HIGH",
        "verified_inpatient": False,
        "official_eligible": False,
        "checked_at": cutoff,
        "admission_at": "2031-02-01T12:00:00+08:00",
        "admission_precision": "second",
        "content_eligible": True,
        "time_eligible": True,
        "admission_basis": {
            "eligible": True,
            "type": "A",
            "sources": ["admission_record"],
            "time_source": ["admission_record"],
            "time_trusted": True,
        },
        "coverage": {
            "clinical": {"completeness": "partial", "complete_sources": [], "through": None},
            "cache": {"completeness": "partial", "complete_sources": [], "through": None},
        },
        "excluded": [
            {
                "key": "consultation_record/n1",
                "reason": "missing_event_time",
                "at": None,
                "modified_at": None,
                "seen": observed,
            },
            {
                "key": "senior_course_record/n1",
                "reason": "missing_event_time",
                "at": None,
                "modified_at": None,
                "seen": observed,
            },
        ],
        "materials": [
            {
                "source": "clinical",
                "kind": "admission_record",
                "key": "admission_record/A1",
                "native": ["R3", "1", "V"],
                "seen": "2031-02-01T23:48:01+08:00",
                "seen_exact": observed,
                "at": "2031-02-01T12:00:00+08:00",
                "modified_at": "2031-02-01T12:00:00+08:00",
                "state": "active",
                "version": "v-a1",
                "data": {
                    "institute_id": "R3",
                    "patient_id": "1",
                    "visit_id": "V",
                    "document_id": "A1",
                    "admission_datetime": "2031-02-01T12:00:00+08:00",
                    "document_status": None,
                    "review_verified": False,
                    "content_origin": "structured",
                    "record_content": "主诉：合成主诉\n现病史：现病史一",
                    "sections": {
                        "chief_complaint": "合成主诉",
                        "history_of_present_illness": "现病史一",
                    },
                    "diagnoses": [
                        {
                            "observed_at": observed,
                            "source_table": "admission_record_diagnosis",
                            "diagnosis_id": "b",
                            "diagnosis_type": "初步诊断",
                            "diagnosis_no": 2,
                            "diagnosis_name": "乙诊断",
                            "diagnosis_code": "I10",
                            "last_modified_time": "2031-02-01T12:00:00+08:00",
                        },
                        {
                            "observed_at": observed,
                            "source_table": "admission_record_diagnosis",
                            "diagnosis_id": "a",
                            "diagnosis_type": "初步诊断",
                            "diagnosis_no": 10,
                            "diagnosis_name": "甲诊断",
                            "last_modified_time": "2031-02-01T12:00:00+08:00",
                        },
                        {
                            "observed_at": observed,
                            "source_table": "admission_record_tcm_diagnosis",
                            "diagnosis_id": "a",
                            "diagnosis_type": "中医诊断",
                            "diagnosis_name": "合成中医",
                        },
                    ],
                },
            },
            {
                "source": "clinical",
                "kind": "admission_record",
                "key": "admission_record/A1b",
                "native": ["R3", "1", "V"],
                "seen": "2031-02-01T23:48:01+08:00",
                "seen_exact": observed,
                "at": "2031-02-01T12:00:00+08:00",
                "modified_at": "2031-02-01T12:00:00+08:00",
                "state": "active",
                "version": "v-a1b",
                "data": {
                    "institute_id": "R3",
                    "patient_id": "1",
                    "visit_id": "V",
                    "document_id": "A1b",
                    "admission_datetime": "2031-02-01T12:00:00+08:00",
                    "document_status": "Save",
                    "review_verified": False,
                    "content_origin": "structured",
                    "record_content": "主诉：第二份部分缺项",
                    "sections": {"chief_complaint": "第二份部分缺项"},
                    "diagnoses": [
                        {
                            "observed_at": observed,
                            "source_table": "admission_record_diagnosis",
                            "diagnosis_id": "a",
                            "diagnosis_type": "初步诊断",
                            "diagnosis_no": 1,
                            "diagnosis_name": "另文书诊断",
                            "last_modified_time": "2031-02-01T12:00:00+08:00",
                        }
                    ],
                },
            },
            {
                "source": "clinical",
                "kind": "senior_course_record",
                "key": "senior_course_record/n3",
                "native": ["R3", "1", "V"],
                "seen": "2031-02-01T23:48:01+08:00",
                "seen_exact": observed,
                "at": "2031-02-01T13:00:00+08:00",
                "modified_at": None,
                "state": "active",
                "version": "v-n3",
                "data": {
                    "institute_id": "R3",
                    "patient_id": "1",
                    "visit_id": "V",
                    "document_id": "n3",
                    "record_content": "有时刻上级医师查房正文",
                },
            },
        ],
        "content_only_materials": [
            {
                "kind": "senior_course_record",
                "key": "senior_course_record/n1",
                "native": ["R3", "1", "V"],
                "seen": "2031-02-01T23:48:01+08:00",
                "seen_exact": observed,
                "at": None,
                "modified_at": "2031-02-01T18:00:00+08:00",
                "version": "v-n1-sr",
                "data": {
                    "institute_id": "R3",
                    "patient_id": "1",
                    "visit_id": "V",
                    "document_id": "n1",
                    "record_time": "2031-02-01T17:00:00+08:00",
                    "submit_datetime": "2031-02-01T17:30:00+08:00",
                    "record_content": "无事件时间上级查房仅内容试评",
                },
            },
            {
                "kind": "consultation_record",
                "key": "consultation_record/n1",
                "native": ["R3", "1", "V"],
                "seen": "2031-02-01T23:48:01+08:00",
                "seen_exact": observed,
                "at": None,
                "modified_at": "2031-02-01T19:00:00+08:00",
                "version": "v-n1-cr",
                "data": {
                    "institute_id": "R3",
                    "patient_id": "1",
                    "visit_id": "V",
                    "document_id": "n1",
                    "record_time": "2031-02-01T18:30:00+08:00",
                    "submit_time": "2031-02-01T18:45:00+08:00",
                    "record_content": "无事件时间会诊记录仅内容试评",
                },
            },
        ],
    }

    # 仅有诊断、无任何正文与章节的入院记录不得构成入院依据
    row_dx_only = {
        **row_multi,
        "patient_id": "2",
        "native": ["R3", "2", "V"],
        "excluded": [],
        "content_only_materials": [],
        "materials": [
            {
                "source": "clinical",
                "kind": "admission_record",
                "key": "admission_record/DX_ONLY",
                "native": ["R3", "2", "V"],
                "seen": "2031-02-01T23:48:01+08:00",
                "seen_exact": observed,
                "at": "2031-02-01T12:00:00+08:00",
                "modified_at": "2031-02-01T12:00:00+08:00",
                "state": "active",
                "version": "v-dx-only",
                "data": {
                    "institute_id": "R3",
                    "patient_id": "2",
                    "visit_id": "V",
                    "document_id": "DX_ONLY",
                    "document_status": "Save",
                    "review_verified": False,
                    "content_origin": "structured",
                    "record_content": "",
                    "sections": {},
                    "diagnoses": [
                        {
                            "observed_at": observed,
                            "source_table": "admission_record_diagnosis",
                            "diagnosis_id": "dx1",
                            "diagnosis_type": "初步诊断",
                            "diagnosis_name": "仅诊断无正文",
                        }
                    ],
                },
            }
        ],
    }

    bid = "r3-batch-01"
    snap = {
        "contract": "clinical_roster_v1",
        "guard_revision": 3,
        "source_id": "clinical_inpatient_v1",
        "batch_id": bid,
        "as_of": cutoff,
        "observed_at": observed,
        "trial_only": True,
        "official_eligible": False,
        "rows": [row_multi, row_dx_only],
        "observation_only": [
            {"institute_id": "R3", "patient_id": "deleted", "visit_id": "V", "native": ["R3", "deleted", "V"], "status": "C2"}
        ],
    }
    dig = sha256_hex(canonical_json(snap))
    eng = _FakeEngine(frozen_by_cutoff={cutoff_dt: (bid, cutoff_dt, observed_dt, dig, snap)})
    adapter = InpatientRosterAdapter(cfg, engine=eng)
    verified = adapter.read_frozen_snapshot(cutoff)
    assert verified["guard_revision"] == 3
    assert verified["observation_only_count"] == 1
    assert verified["trial_only"] is True and verified["official_eligible"] is False

    # 1. 多文书逐篇消费、章节不跨文书补齐、Save/NULL 保留 review_verified=False、诊断独立映射不拼正文
    loaded = load_running_case(verified, CaseRef("R3", "1", "V"))
    assert loaded.guard_revision == 3
    assert loaded.verified_inpatient is False and loaded.is_trial is True
    assert loaded.has_admission_basis is True and loaded.admission_basis_type == "A"
    adm_docs = loaded.documents["admission_record"]
    assert [d["document_id"] for d in adm_docs] == ["A1", "A1b"]
    assert adm_docs[0]["document_status"] is None and adm_docs[0]["review_verified"] is False
    assert adm_docs[1]["document_status"] == "Save" and adm_docs[1]["review_verified"] is False
    assert adm_docs[0]["chief_complaint"] == "合成主诉"
    assert adm_docs[0]["history_of_present_illness"] == "现病史一"
    assert adm_docs[1]["chief_complaint"] == "第二份部分缺项"
    assert "history_of_present_illness" not in adm_docs[1]
    assert "乙诊断" not in adm_docs[0]["record_content"]

    dx_docs = loaded.documents["admission_record_diagnosis"]
    tcm_docs = loaded.documents["admission_record_tcm_diagnosis"]
    assert len(dx_docs) == 3
    assert {(d["document_id"], d["diagnosis_id"], d["diagnosis_name"]) for d in dx_docs} == {
        ("A1", "b", "乙诊断"),
        ("A1", "a", "甲诊断"),
        ("A1b", "a", "另文书诊断"),
    }
    assert len(tcm_docs) == 1 and tcm_docs[0]["diagnosis_name"] == "合成中医"

    # 2. 混合存在有时刻与无时刻文书：时限读取器只见有时刻 n3 且禁止推定临床缺失；内容读取器逐文书可见且 n1 零伪造时间
    sr_time = loaded.read_for_timeliness(
        source_key="senior_course_record",
        institute_id="R3",
        patient_id="1",
        visit_id="V",
        source_schema=None,
    )
    assert [r["document_id"] for r in sr_time.rows] == ["n3"]
    assert sr_time.rows[0]["round_time"] == "2031-02-01T13:00:00+08:00"
    assert sr_time.material_scope["can_judge_clinical_absence"] is False

    sr_content = loaded.read(
        source_key="senior_course_record",
        institute_id="R3",
        patient_id="1",
        visit_id="V",
        source_schema=None,
    )
    assert [r["document_id"] for r in sr_content.rows] == ["n3", "n1"]
    n1_sr = sr_content.rows[1]
    assert n1_sr["_material_key"] == "senior_course_record/n1"
    assert n1_sr["_material_version"] == "v-n1-sr"
    assert n1_sr["_event_time_missing"] is True
    for forbidden_ts in ("round_time", "record_time", "submit_datetime", "modified_at", "seen", "at"):
        assert forbidden_ts not in n1_sr

    cr_time = loaded.read_for_timeliness(
        source_key="consultation_record",
        institute_id="R3",
        patient_id="1",
        visit_id="V",
        source_schema=None,
    )
    assert cr_time.rows == ()
    assert cr_time.material_scope["can_judge_clinical_absence"] is False

    cr_content = loaded.read(
        source_key="consultation_record",
        institute_id="R3",
        patient_id="1",
        visit_id="V",
        source_schema=None,
    )
    assert len(cr_content.rows) == 1 and cr_content.rows[0]["document_id"] == "n1"
    for forbidden_ts in ("consultation_time", "record_time", "submit_time", "modified_at", "seen", "at"):
        assert forbidden_ts not in cr_content.rows[0]

    # 3. 仅有诊断无临床正文不得构成入院依据
    dx_only_case = load_running_case(verified, CaseRef("R3", "2", "V"))
    assert dx_only_case.has_admission_basis is False
    assert dx_only_case.admission_basis_type == "none"

    # 4. 反例防护：已删除状态、重复 document_id、跨文书诊断、未来 observed_at 与章节冲突均须拒绝
    bad_deleted = deepcopy(snap)
    bad_deleted["rows"] = [deepcopy(row_multi)]
    bad_deleted["rows"][0]["materials"][0]["data"]["record_status"] = "已删除"
    eng_del = _FakeEngine(
        frozen_by_cutoff={cutoff_dt: (bid, cutoff_dt, observed_dt, sha256_hex(canonical_json(bad_deleted)), bad_deleted)}
    )
    with pytest.raises(InpatientRosterIntegrityError) as exc_del:
        InpatientRosterAdapter(cfg, engine=eng_del).read_frozen_snapshot(cutoff)
    assert exc_del.value.code == "inpatient_roster_invalid_document_status"

    bad_cross_dx = deepcopy(snap)
    bad_cross_dx["rows"] = [deepcopy(row_multi)]
    bad_cross_dx["rows"][0]["materials"][0]["data"]["diagnoses"][0]["document_id"] = "OTHER_DOC"
    eng_cdx = _FakeEngine(
        frozen_by_cutoff={cutoff_dt: (bid, cutoff_dt, observed_dt, sha256_hex(canonical_json(bad_cross_dx)), bad_cross_dx)}
    )
    with pytest.raises(InpatientRosterIntegrityError) as exc_cdx:
        InpatientRosterAdapter(cfg, engine=eng_cdx).read_frozen_snapshot(cutoff)
    assert exc_cdx.value.code == "inpatient_roster_cross_document_diagnosis"

    bad_dup_doc = deepcopy(snap)
    bad_dup_doc["rows"] = [deepcopy(row_multi)]
    bad_dup_doc["rows"][0]["materials"][1]["key"] = "admission_record/A1"
    bad_dup_doc["rows"][0]["materials"][1]["data"]["document_id"] = "A1"
    eng_dup = _FakeEngine(
        frozen_by_cutoff={cutoff_dt: (bid, cutoff_dt, observed_dt, sha256_hex(canonical_json(bad_dup_doc)), bad_dup_doc)}
    )
    with pytest.raises(InpatientRosterIntegrityError) as exc_dup:
        InpatientRosterAdapter(cfg, engine=eng_dup).read_frozen_snapshot(cutoff)
    assert exc_dup.value.code == "inpatient_roster_duplicate_document_id"

    bad_future_dx_obs = deepcopy(snap)
    bad_future_dx_obs["rows"] = [deepcopy(row_multi)]
    bad_future_dx_obs["rows"][0]["materials"][0]["data"]["diagnoses"][0]["observed_at"] = "2031-02-02T00:00:00.000001+08:00"
    eng_fdx = _FakeEngine(
        frozen_by_cutoff={cutoff_dt: (bid, cutoff_dt, observed_dt, sha256_hex(canonical_json(bad_future_dx_obs)), bad_future_dx_obs)}
    )
    with pytest.raises(InpatientRosterIntegrityError) as exc_fdx:
        InpatientRosterAdapter(cfg, engine=eng_fdx).read_frozen_snapshot(cutoff)
    assert exc_fdx.value.code == "inpatient_roster_future_material"
    with pytest.raises(ValueError, match="invalid frozen material"):
        load_running_case(bad_future_dx_obs, CaseRef("R3", "1", "V"), allow_verified=False)

    # 5. 实际业务规则消费验证（零真实模型）：
    #    - 混存有时刻 n3 + 无时刻 n1 时，LX0609-02-01-01 消费有时刻 n3 返回 S01；
    #    - 仅有无时刻 n1（at=null，纵有 record_time/submit_datetime/seen）时，LX0609-02-01-01 不得判 S01 或 S02；
    #    - 结构化 sections.chief_complaint 超 20 字时，LX0609-01-01-02 实际消费结构化主诉检出 S02；
    #    - 无时刻会诊正文不得令 LX0609-03-01-01 误认会诊已执行。
    import asyncio
    import types
    from app.core.settings import get_settings
    from app.services.running_qc import evaluate_running_case

    dummy_llm = types.SimpleNamespace()
    eval_mixed = asyncio.run(
        evaluate_running_case(
            loaded,
            rule_ids=("LX0609-02-01-01", "LX0609-03-01-01"),
            llm_client=dummy_llm,
            settings=get_settings(),
        )
    )
    by_rule_mixed = {r["rule_id"]: r["business_status_code"] for r in eval_mixed["results"]}
    assert by_rule_mixed["LX0609-02-01-01"] == "S01"
    assert by_rule_mixed["LX0609-03-01-01"] == "S04"  # 仅有无时刻会诊正文不得直接判已执行

    # 仅留无时刻查房 n1（移除有时刻 n3）+ 构造超 20 字结构化主诉（缺少其余章节）验证实际消费
    row_untimed_and_long_cc = deepcopy(row_multi)
    row_untimed_and_long_cc["materials"] = [
        m for m in row_untimed_and_long_cc["materials"] if m["key"] == "admission_record/A1b"
    ]
    long_cc = "反复胸闷气促伴双下肢水肿加重并夜间阵发性呼吸困难十余天入院检查"
    row_untimed_and_long_cc["materials"][0]["data"]["sections"] = {"chief_complaint": long_cc}
    row_untimed_and_long_cc["materials"][0]["data"]["record_content"] = f"主诉：{long_cc}"
    snap_u = deepcopy(snap)
    snap_u["rows"] = [row_untimed_and_long_cc]
    case_u = load_running_case(snap_u, CaseRef("R3", "1", "V"), allow_verified=False)
    eval_u = asyncio.run(
        evaluate_running_case(
            case_u,
            rule_ids=("LX0609-02-01-01", "LX0609-01-01-02"),
            llm_client=dummy_llm,
            settings=get_settings(),
        )
    )
    by_rule_u = {r["rule_id"]: r for r in eval_u["results"]}
    assert by_rule_u["LX0609-02-01-01"]["business_status_code"] == "S04"  # 绝不用 record_time/submit_datetime/seen 伪造查房时刻
    # LX0609-01-01-02 真实消费 data.sections.chief_complaint 触发 requirement_violated，
    # 同时因 completeness=partial 被最终门控保守置为 S04（严禁由来源不完整直接判临床缺陷 S02）
    r_0102 = by_rule_u["LX0609-01-01-02"]
    assert r_0102["business_status_code"] == "S04"
    assert r_0102["reason_code"] == "source_readiness_unproven"
    assert (r_0102.get("data_gap_details") or {}).get("trigger_reason_code") == "requirement_violated"


@pytest.mark.parametrize("partial_source", ["clinical", "cache", None])
def test_verified_roster_requires_both_sources_complete(partial_source):
    """在院身份与来源完整性分别核验，只有完整对照进入正式队列。"""
    row = _make_contract_row(status="VERIFIED", verified_inpatient=True, official_eligible=True)
    for name, coverage in row["coverage"].items():
        if name != partial_source:
            coverage.update(completeness="complete", through=row["checked_at"])
    frozen = _make_contract_snapshot(rows=[row], trial_only=False, official_eligible=True)
    adapter = InpatientRosterAdapter(
        InpatientRosterAdapterConfig(enabled=True),
        engine=_FakeEngine(frozen_by_cutoff={frozen[1]: frozen}),
    )
    snapshot = adapter.read_frozen_snapshot(frozen[1])
    case = load_running_case(snapshot, CaseRef(*row["native"]), allow_verified=True)
    records, _, _ = collect_inpatient_roster_admission_records(
        adapter, source_id=adapter.source_id, institute_id="HOSP_A",
        department=None, running_as_of=row["checked_at"],
    )
    assert case.is_trial == records[0]["is_trial"] == (partial_source is not None)
    assert row["status"] == "VERIFIED" and row["verified_inpatient"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["partial_failed", "failed", "canceled"])
async def test_inpatient_shard_real_failure_accounting(monkeypatch, scenario):
    """经真实工作区服务完成任务及070/071，单例失败不影响其他病例。"""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from app.services import custom_qc_workspace_service as ws_mod
    from app.services import running_qc_worker_adapter as shard
    from app.services import sichuan_workspace_batch_worker as worker
    from app.services.running_qc_scheduled_pipeline import sync_completed_workspace_running_job

    engine, factory, tracking, store, _, _ = _setup_isolated_app(monkeypatch)
    monkeypatch.setattr(ws_mod, "DB_SCHEMA_MODE", "single")
    monkeypatch.setattr(ws_mod, "SessionLocal", factory)
    monkeypatch.setattr(clinical_sources, "fixed_cdm", lambda: False)
    monkeypatch.setattr(clinical_sources, "freeze", lambda *args, **kw: None)
    monkeypatch.setattr(worker, "get_product_activation_service", MagicMock())
    monkeypatch.setattr(worker, "assert_luxian_0609_task_settings_match", MagicMock())
    monkeypatch.setattr(worker, "assert_luxian_0609_task_runtime_match", MagicMock())
    monkeypatch.setattr(worker, "assert_luxian_0609_customer_native_delivery_ready", MagicMock())
    ws = ws_mod.CustomQCWorkspaceService(readonly=True)
    ws._batch_job_table.create(engine, checkfirst=True)
    ws._record_result_envelope_table.create(engine, checkfirst=True)
    day = "2026-12-30"
    rule = "LX0609-01-01-01"
    rows = [_make_contract_row(pid=f"P{i}", vid=f"V{i}") for i in range(2)]
    frozen = _make_contract_snapshot(day=day, rows=rows)
    adapter = InpatientRosterAdapter(
        InpatientRosterAdapterConfig(enabled=True),
        engine=_FakeEngine(frozen_by_cutoff={frozen[1]: frozen}),
    )
    ws.running_roster_reader = adapter
    records, _, meta = collect_inpatient_roster_admission_records(
        adapter, source_id=adapter.source_id, institute_id="HOSP_A",
        department=None, running_as_of=frozen[1].isoformat(),
    )
    refs = [CaseRef(*row["native"]) for row in rows]
    try:
        job = ws.create_batch_job(
            draft={"id": rule, "rule_code": rule, "rule_name": "入院记录"},
            created_by="synthetic", scope="running", total_records=2,
            record_refs=refs, record_ids=[ref.visit_id for ref in refs],
            filters={
                "rule_set_key": worker.LUXIAN_0609_RULE_SET_KEY,
                "rule_ids": [rule], "scoped_customer_rule_ids": [rule],
                "daily_schedule": {
                    **meta, "run_id": str(uuid4()), "trigger_mode": "scheduled",
                    "qc_date": day, "institute_id": "HOSP_A", "running_as_of": frozen[1].isoformat(),
                    "frozen_denominator_refs": records,
                },
            },
        )
        job_id = job["id"]
        calls = []
        evaluate = shard.evaluate_running_case

        async def evaluate_with_fault(case, **kwargs):
            calls.append(case.ref.visit_id)
            if scenario == "canceled":
                ws.cancel_batch_job(job_id=job_id)
            elif scenario == "failed" or case.ref == refs[1]:
                raise TimeoutError("PRIVATE_TEST_TEXT")
            return await evaluate(case, **kwargs)

        monkeypatch.setattr(shard, "evaluate_running_case", evaluate_with_fault)
        await worker.run_sichuan_workspace_batch_job(
            job_id, workspace=ws, qc_service_provider=AsyncMock(return_value=SimpleNamespace()),
        )
        saved = ws.get_batch_job(job_id=job_id)
        runs = tracking.list_daily_runs(source_id=adapter.source_id)
        if scenario == "canceled":
            assert calls == ["V0"] and saved["status"] == "canceled" and not runs
            return

        expected = int(scenario == "partial_failed")
        assert calls == ["V0", "V1"]
        assert saved["summary"]["execution_status"] == scenario
        assert saved["summary"]["completed_rule_count"] == len(saved["items"]) == expected
        assert saved["summary"]["failed_rule_count"] == len(saved["failed_records"]) == 2 - expected
        assert all(f["reason_code"] == "model_timeout" for f in saved["failed_records"])
        assert "PRIVATE_TEST_TEXT" not in str(saved)
        assert len(runs) == 1 and runs[0]["is_trial"]
        sync_completed_workspace_running_job(
            ws, job_id=job_id, summary=saved["summary"], items=saved["items"],
            failed_records=saved["failed_records"], error_message=saved["error_message"],
        )
        assert len(tracking.list_daily_runs(source_id=adapter.source_id)) == 1
        cases = store.list_case_snapshots(run_ids=[runs[0]["id"]])
        assert len(cases) == 2
        assert {c["visit_id"]: c["qc_execution_status"] for c in cases} == {
            "V0": "completed" if expected else "failed", "V1": "failed",
        }
    finally:
        engine.dispose()

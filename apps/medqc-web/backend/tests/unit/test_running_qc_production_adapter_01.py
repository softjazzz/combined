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

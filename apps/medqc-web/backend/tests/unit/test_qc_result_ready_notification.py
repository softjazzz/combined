"""真实保存事务、结果通知归属、重复刷新和重试失效回归。"""

import json
from datetime import datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from app.services import custom_qc_workspace_service as workspace_module
from app.services.custom_qc_workspace_service import CustomQCWorkspaceService
from app.services.doctor_notification_service import (
    DoctorNotificationService,
    Notification,
)
from app.services.defect_rectification_service import RectificationError
from app.database.models.v36_reports import SysUser, DefectRectification, QCAppeal
from app.services.luxian_0609.basic_timeliness_customer_projection import (
    safe_basic_timeliness_customer_display_facts,
)
from app.services.qc_result_ready_notification import SOURCE

pytestmark = pytest.mark.usefixtures("workspace_tables_without_database")


def legal_item():
    return {
        "record_id": "V",
        "visit_id": "V",
        "institute_id": "I",
        "patient_id": "P",
        "schema_version": "lx0609-customer-result-v2",
        "rule_id": "LX0609-01-01-01",
        "status": "compliant",
        "result_status": "compliant",
        "display_status": "compliant",
        "is_compliant": True,
        "reason_code": "requirement_satisfied",
        "conclusion": "已核对",
        "customer_display_facts": safe_basic_timeliness_customer_display_facts(
            rule_id="LX0609-01-01-01",
            raw={
                "failure_kind": "timeliness_requirement_satisfied",
                "target_document": "admission_record",
                "source_label": "入院记录",
                "timeliness_state": "within",
                "threshold_hours": 24,
                "elapsed_hours": 1.0,
            },
        ),
    }


@pytest.fixture
def storage(monkeypatch):
    engine = sa.create_engine(
        "sqlite://", poolclass=sa.pool.StaticPool, connect_args={"check_same_thread": False},
        execution_options={"schema_translate_map": {"qc": None}}
    )
    monkeypatch.setattr(workspace_module, "engine", engine)
    monkeypatch.setattr(workspace_module, "_draft_schema", lambda: None)
    service = CustomQCWorkspaceService(readonly=True)
    service._batch_job_table = service._batch_job_table.to_metadata(
        sa.MetaData(), schema=None
    )
    service._record_result_envelope_table = (
        service._record_result_envelope_table.to_metadata(sa.MetaData(), schema=None)
    )
    for table in (
        service._batch_job_table,
        service._record_result_envelope_table,
        SysUser.__table__,
        Notification.__table__,
        DefectRectification.__table__,
        QCAppeal.__table__,
    ):
        table.create(engine)
    sessions = sessionmaker(engine)
    monkeypatch.setattr(workspace_module, "_session", sessions)
    with sessions.begin() as session:
        for name, role, institution in (
            ("owner", "qc_manager", "I"),
            ("other", "qc_manager", "I"),
            ("doc", "doctor", "I"),
        ):
            session.add(
                SysUser(
                    id=name,
                    username=name,
                    display_name=name,
                    role=role,
                    roles_json=json.dumps([role]),
                    institute_id=institution,
                    department="合成科室",
                    is_active=True,
                )
            )
    yield service, sessions, DoctorNotificationService(sessions)
    engine.dispose()


def insert_job(storage, *, scene="running", job_id="J", **changes):
    service, sessions, _ = storage
    row = dict(
        id=job_id,
        draft_id="sichuan-rule-library",
        created_by="owner",
        scene=scene,
        status="queued",
        rule_code="LX0609",
        rule_name="合成结果通知",
        scope=scene,
        job_kind="leaf",
        total_records=1,
        created_at=datetime(2026, 10, 25),
        updated_at=datetime(2026, 10, 25),
        filters_json=json.dumps(
            {
                "rule_set_key": "luxian_0609_qc_v1",
                "rule_set_version": "2026-06-09",
                "rule_ids": ["LX0609-01-01-01"],
                "record_refs": [
                    {"institute_id": "I", "patient_id": "P", "visit_id": "V"}
                ],
            }
        ),
    )
    row.update(changes)
    with sessions.begin() as session:
        session.execute(service._batch_job_table.insert().values(**row))


def complete(storage, job_id="J", **changes):
    service, _, _ = storage
    attempt = service.mark_batch_job_running(job_id=job_id)
    assert isinstance(attempt, str)
    kwargs = dict(
        summary={
            "execution_status": "completed",
            "total_records": 1,
            "success_count": 1,
        },
        items=[legal_item()],
        failed_records=[],
    )
    kwargs.update(changes)
    assert (
        service.complete_batch_job(
            job_id=job_id, attempt_filters_json=attempt, **kwargs
        )
        is True
    )
    return attempt


@pytest.mark.parametrize("scene", ["running", "final"])
def test_saved_completion_notifies_only_persistent_requester_and_exact_result(
    storage, scene
):
    service, sessions, notifications = storage
    insert_job(storage, scene=scene)
    complete(storage)
    page = notifications.list("owner")
    assert page["total"] == page["unread_count"] == 1
    item = page["items"][0]
    assert (
        item["title"]
        == {"running": "运行质控结果已就绪", "final": "终末质控结果已就绪"}[scene]
    )
    assert item["source_key"] == SOURCE
    assert item["interaction_target"] == {"kind": "qc_result_ready", "id": item["id"]}
    assert (
        notifications.list("other")["total"] == notifications.list("doc")["total"] == 0
    )
    assert notifications.result_ready(
        "owner", item["id"], lambda job, actor: (job, actor)
    ) == ("J", "owner")
    with pytest.raises(RectificationError):
        notifications.result_ready(
            "other", item["id"], lambda *_: pytest.fail("越权调用读取")
        )
    notifications.mark_read("owner", item["id"])
    assert notifications.list("owner")["unread_count"] == 0
    with sessions() as session:
        assert (
            session.scalar(sa.select(service._batch_job_table.c.status)) == "completed"
        )


def test_persistent_sync_admin_can_read_own_cross_institute_result_notice(storage):
    _, sessions, notifications = storage
    with sessions.begin() as session:
        owner = session.get(SysUser, "owner")
        owner.role = "sync_admin"
        owner.roles_json = '["sync_admin"]'
        owner.institute_id = "another-institute"
    insert_job(storage)
    complete(storage)
    page = notifications.list("owner")
    assert page["total"] == page["unread_count"] == 1
    item = page["items"][0]
    assert notifications.result_ready("owner", item["id"], lambda job, actor: (job, actor)) == ("J", "owner")
    assert notifications.list("other")["total"] == 0
    notifications.mark_read("owner", item["id"])
    assert notifications.list("owner")["unread_count"] == 0


def test_parent_child_and_repeated_refresh_have_one_notice_and_preserve_read(storage):
    service, sessions, notifications = storage
    insert_job(storage, job_id="parent", job_kind="parent", child_job_ids_json='["J"]')
    insert_job(storage, parent_job_id="parent")
    complete(storage)
    item = notifications.list("owner")["items"][0]
    assert item["record_id"] == "parent"
    notifications.mark_read("owner", item["id"])
    service.refresh_parent_batch_job(parent_job_id="parent")
    page = notifications.list("owner")
    assert page["total"] == 1 and page["unread_count"] == 0
    assert page["items"][0]["id"] == item["id"]
    assert (
        notifications.result_ready("owner", item["id"], lambda job, _: job) == "parent"
    )
    with sessions() as session:
        assert session.scalar(sa.select(sa.func.count()).select_from(Notification)) == 1


def test_retry_preserves_old_notice_without_retargeting_new_round(storage, monkeypatch):
    from app.services import saved_result_access
    monkeypatch.setattr(saved_result_access, "saved_result_institute_scope", lambda _: "I")
    service, sessions, notifications = storage
    insert_job(storage)
    stale = complete(storage)
    old = notifications.list("owner")["items"][0]["id"]
    retry = service.retry_batch_job(job_id="J", created_by="owner")
    assert retry and retry["id"] != "J"
    assert notifications.list("owner")["unread_count"] == 1
    assert notifications.list("owner")["total"] == 1
    assert notifications.result_ready("owner", old, lambda job, _: job) == "J"
    assert (
        service.complete_batch_job(
            job_id="J",
            attempt_filters_json=stale,
            summary={"total_records": 1},
            items=[legal_item()],
            failed_records=[],
        )
        is False
    )
    complete(storage, job_id=retry["id"])
    page = notifications.list("owner")
    assert page["total"] == 2
    targets = {
        row["id"]: notifications.result_ready("owner", row["id"], lambda job, _: job)
        for row in page["items"]
    }
    assert targets[old] == "J"
    assert set(targets.values()) == {"J", retry["id"]}
    with sessions() as session:
        assert session.scalar(sa.select(sa.func.count()).select_from(Notification)) == 2
    assert page["unread_count"] == 1
    assert next(row for row in page["items"] if row["id"] == old)["is_read"]
    notifications.mark_read("owner", old)
    assert notifications.list("owner")["unread_count"] == 1


@pytest.mark.parametrize(
    "mode",
    [
        "zero",
        "failed",
        "canceled",
        "invalid",
        "no_persist",
        "inactive",
        "doctor",
        "cross_institute",
    ],
)
def test_no_false_ready_notice(storage, mode):
    service, sessions, notifications = storage
    insert_job(storage)
    if mode in {"inactive", "doctor", "cross_institute"}:
        with sessions.begin() as session:
            user = session.get(SysUser, "owner")
            if mode == "inactive":
                user.is_active = False
            if mode == "doctor":
                user.role, user.roles_json = "doctor", '["doctor"]'
            if mode == "cross_institute":
                user.institute_id = "OTHER"
        complete(storage)
    elif mode == "canceled":
        attempt = service.mark_batch_job_running(job_id="J")
        service.cancel_batch_job(job_id="J", created_by="owner")
        assert (
            service.complete_batch_job(
                job_id="J",
                attempt_filters_json=attempt,
                summary={"total_records": 1},
                items=[legal_item()],
                failed_records=[],
            )
            is False
        )
    elif mode == "invalid":
        bad = legal_item()
        bad["patient_id"] = ""
        with pytest.raises(ValueError):
            complete(storage, items=[bad])
    elif mode == "failed":
        complete(storage, summary={"execution_status": "failed", "total_records": 1,
                                  "completed_rule_count": 0, "failed_rule_count": 1},
                 items=[], failed_records=[_failure("P", "V")])
    else:
        complete(
            storage,
            items=[] if mode == "zero" else [legal_item()],
            persist_record_envelopes=mode != "no_persist",
        )
    with sessions() as session:
        assert session.scalar(sa.select(sa.func.count()).select_from(Notification)) == 0


def _failure(patient_id, visit_id):
    return dict(institute_id="I", patient_id=patient_id, visit_id=visit_id,
                rule_id="LX0609-01-01-01", error_phase="execution")


def test_partial_batch_notifies_only_owner_about_delivered_records(storage):
    _, _, notifications = storage
    insert_job(storage, total_records=2, filters_json=json.dumps({
        "rule_set_key": "luxian_0609_qc_v1", "rule_set_version": "2026-06-09",
        "rule_ids": ["LX0609-01-01-01"],
        "record_refs": [dict(institute_id="I", patient_id=p, visit_id=v)
                        for p, v in (("P", "V"), ("P2", "V2"))],
    }))
    complete(storage, summary={"execution_status": "partial_failed", "total_records": 2,
                               "completed_rule_count": 1, "failed_rule_count": 1},
             failed_records=[_failure("P2", "V2")])
    page = notifications.list("owner")
    assert page["unread_count"] == 1
    item = page["items"][0]
    assert "1 份" in item["content"]
    assert "P2" not in item["content"]
    assert notifications.result_ready("owner", item["id"], lambda job, _: job) == "J"
    assert notifications.list("other")["total"] == notifications.list("doc")["total"] == 0


def test_notice_write_failure_preserves_results_and_recovers_once(storage):
    from app.services.qc_result_ready_notification import retry_pending_result_ready

    service, sessions, notifications = storage
    insert_job(storage)
    table = service._batch_job_table

    # 数据库实际拒绝 INSERT，不能只模拟 service 方法抛错。
    with sessions.begin() as session:
        session.execute(sa.text("""
            CREATE TRIGGER block_notice BEFORE INSERT ON notifications
            BEGIN SELECT RAISE(ABORT, '合成消息写入失败'); END
        """))
    complete(storage)
    with sessions.begin() as session:
        session.execute(sa.text("DROP TRIGGER block_notice"))
    assert notifications.list("owner")["total"] == 0
    with sessions.begin() as session:
        assert session.scalar(sa.select(table.c.status)) == "completed"
        summary = json.loads(session.scalar(sa.select(table.c.summary_json)))
        marker = summary["result_ready_pending"]["J"]
        assert marker["attempts"] == 1
        assert "合成消息" not in str(summary)
        envelopes = service._record_result_envelope_table
        assert session.scalar(sa.select(envelopes.c.result_count)) == 1
        assert marker["delivered_ids"] == [session.scalar(sa.select(envelopes.c.id))]
        # 重投前收件人失权，不能发出也不能清掉标记。
        session.get(SysUser, "owner").institute_id = "OTHER"
        assert not retry_pending_result_ready(session, job_id="J", now=datetime(2026, 12, 1))
        session.get(SysUser, "owner").institute_id = "I"
        assert retry_pending_result_ready(session, job_id="J", now=datetime(2026, 12, 1))
    with sessions.begin() as session:
        assert "result_ready_pending" not in json.loads(session.scalar(sa.select(table.c.summary_json)))
        assert not retry_pending_result_ready(session, job_id="J", now=datetime(2026, 12, 2))
    assert notifications.list("owner")["total"] == 1


def test_superseded_pending_notice_cannot_return_as_unread(storage, monkeypatch):
    from app.services import saved_result_access
    from app.services.qc_result_ready_notification import retry_pending_result_ready

    monkeypatch.setattr(saved_result_access, "saved_result_institute_scope", lambda _: "I")
    service, sessions, notifications = storage
    insert_job(storage)
    table = service._batch_job_table
    with sessions.begin() as session:
        session.execute(sa.text("""
            CREATE TRIGGER block_notice BEFORE INSERT ON notifications
            BEGIN SELECT RAISE(ABORT, '合成消息写入失败'); END
        """))
    complete(storage)
    with sessions.begin() as session:
        session.execute(sa.text("DROP TRIGGER block_notice"))
    retry = service.retry_batch_job(job_id="J", created_by="owner")
    with sessions.begin() as session:
        stmt = sa.select(table.c.summary_json).where(table.c.id == "J")
        assert json.loads(session.scalar(stmt))["result_ready_pending"]["J"]["attempts"] == 1
    complete(storage, job_id=retry["id"])
    with sessions.begin() as session:
        assert "result_ready_pending" not in json.loads(session.scalar(stmt))
        assert not retry_pending_result_ready(session, job_id="J", now=datetime(2026, 12, 2))
    page = notifications.list("owner")
    assert page["total"] == page["unread_count"] == 1
    assert notifications.result_ready("owner", page["items"][0]["id"], lambda job, _: job) == retry["id"]


def test_failed_partial_delivery_retry_only_notifies_original_cases(storage):
    from app.services.qc_result_ready_notification import publish_result_ready, retry_pending_result_ready
    from app.services.case_identity import CaseRef

    service, sessions, notifications = storage
    test_refs = [CaseRef("I", "P", "V"), CaseRef("I", "P2", "V2")]
    insert_job(storage, total_records=2, filters_json=json.dumps({
        "rule_set_key": "luxian_0609_qc_v1", "rule_set_version": "2026-06-09",
        "rule_ids": ["LX0609-01-01-01"], "record_refs": [ref.as_dict() for ref in test_refs],
    }))
    jobs = service._batch_job_table
    envelopes = service._record_result_envelope_table
    with sessions.begin() as session:
        session.execute(sa.text("""
            CREATE TRIGGER block_notice BEFORE INSERT ON notifications
            BEGIN SELECT RAISE(ABORT, '通知暂不可用'); END
        """))
    complete(storage, summary={"execution_status": "partial_failed", "total_records": 2,
                               "completed_rule_count": 1, "failed_rule_count": 1},
             failed_records=[_failure("P2", "V2")])
    now = datetime(2026, 12, 3)
    with sessions.begin() as session:
        session.execute(sa.text("DROP TRIGGER block_notice"))
        row = session.execute(sa.select(jobs)).mappings().one()
        service._write_record_result_envelopes(
            session, job_row=row, now=now, expected_record_refs=[test_refs[1]],
            items=[{**legal_item(), **test_refs[1].as_dict(), "record_id": "V2"}],
        )
        added = session.scalar(sa.select(envelopes.c.id).where(envelopes.c.visit_id == "V2"))
        assert publish_result_ready(
            session, job_row={"id": "J", "status": "completed", "summary_json": "{}"},
            jobs=jobs, envelopes=envelopes, now=now, delivery_job_id="new", delivered_ids=[added],
        )
    with sessions.begin() as session:
        assert retry_pending_result_ready(session, job_id="J", now=now)
    with sessions() as session:
        rows = session.scalars(sa.select(Notification)).all()
        assert sorted(r.visit_id for r in rows) == ["V", "V2"]
        assert all("1 份" in r.content and r.record_id == "J" for r in rows)
    assert notifications.list("owner")["unread_count"] == 2


def test_failed_retry_and_unrelated_success_never_clear_source_notice(storage, monkeypatch):
    from app.services import saved_result_access

    monkeypatch.setattr(saved_result_access, "saved_result_institute_scope", lambda _: "I")
    service, _, notifications = storage
    insert_job(storage)
    complete(storage)
    original = notifications.list("owner")["items"][0]
    child = service.retry_batch_job(job_id="J", created_by="owner")
    complete(storage, child["id"], summary={"execution_status": "failed", "total_records": 1,
                                            "completed_rule_count": 0, "failed_rule_count": 1},
             items=[], failed_records=[_failure("P", "V")])
    assert notifications.list("owner")["unread_count"] == 1
    insert_job(storage, job_id="independent")
    complete(storage, "independent")
    assert notifications.list("owner")["unread_count"] == 2
    assert notifications.result_ready("owner", original["id"], lambda job, _: job) == "J"


def test_primary_envelope_insert_error_cannot_be_swallowed_by_notice_savepoint(storage):
    service, sessions, _ = storage
    insert_job(storage)
    with sessions.begin() as session:
        session.execute(sa.text("""
            CREATE TRIGGER reject_primary BEFORE INSERT ON luxian_0609_record_result_envelopes
            BEGIN SELECT RAISE(ABORT, '合成信封写入失败'); END
        """))
    with pytest.raises(sa.exc.IntegrityError, match="合成信封写入失败"):
        complete(storage)
    with sessions() as session:
        assert session.scalar(sa.select(service._batch_job_table.c.status)) == "running"
        assert session.scalar(sa.select(Notification.id)) is None


def test_primary_commit_failure_rolls_back_results_and_notice(storage):
    service, sessions, _ = storage
    insert_job(storage)

    def fail(session):
        if not session.in_nested_transaction() and session.scalar(sa.select(Notification.id)):
            raise RuntimeError("合成主事务提交失败")

    sa.event.listen(sessions, "before_commit", fail)
    try:
        with pytest.raises(RuntimeError, match="合成主事务提交失败"):
            complete(storage)
    finally:
        sa.event.remove(sessions, "before_commit", fail)
    with sessions() as session:
        assert session.scalar(sa.select(service._batch_job_table.c.status)) == "running"
        assert session.scalar(sa.select(service._record_result_envelope_table.c.id)) is None
        assert session.scalar(sa.select(Notification.id)) is None


def test_frozen_coordinates_and_actual_role_are_rechecked_for_list_count_read(storage):
    _, sessions, notifications = storage
    insert_job(storage)
    complete(storage)
    id = notifications.list("owner")["items"][0]["id"]
    with sessions.begin() as session:
        session.get(Notification, id).patient_id = "FORGED"
    assert (
        notifications.list("owner")["total"]
        == notifications.list("owner")["unread_count"]
        == 0
    )
    with pytest.raises(RectificationError):
        notifications.mark_read("owner", id)
    with sessions.begin() as session:
        session.get(Notification, id).patient_id = "P"
        session.get(SysUser, "owner").roles_json = '["doctor"]'
    assert notifications.list("owner")["total"] == 0


@pytest.mark.parametrize(
    "legacy", ["no_table", "old_columns", "custom_draft", "outpatient"]
)
def test_unsupported_or_old_notification_schema_does_not_break_existing_completion(
    storage, legacy
):
    service, sessions, _ = storage
    insert_job(
        storage,
        **(
            {"draft_id": "custom-draft"}
            if legacy == "custom_draft"
            else {"scene": "outpatient"}
            if legacy == "outpatient"
            else {}
        ),
    )
    engine = sessions.kw["bind"]
    if legacy in {"no_table", "old_columns"}:
        Notification.__table__.drop(engine)
        if legacy == "old_columns":
            sa.Table(
                "notifications",
                sa.MetaData(),
                sa.Column("id", sa.String, primary_key=True),
            ).create(engine)
    complete(storage)
    with sessions() as session:
        assert (
            session.scalar(sa.select(service._batch_job_table.c.status)) == "completed"
        )
        assert (
            session.scalar(
                sa.select(sa.func.count()).select_from(
                    service._record_result_envelope_table
                )
            )
            == 1
        )


def test_notification_result_reuses_formal_projection_without_runtime_ddl(monkeypatch):
    from app.routers import notifications, qc_sichuan

    seen = []

    class ReadonlyWorkspace:
        def __init__(self, *, readonly):
            assert readonly is True

        def get_batch_job(self, *, job_id, created_by):
            seen.append((job_id, created_by))
            return {
                "id": job_id,
                "draft_id": "sichuan-rule-library",
                "status": "completed",
                "filters": {"rule_set_key": "luxian_0609_qc_v1"},
            }

    monkeypatch.setattr(workspace_module, "CustomQCWorkspaceService", ReadonlyWorkspace)

    def hydrate(*, workspace, job):
        return {**job, "items": ["formal-canonical"]}

    monkeypatch.setattr(
        qc_sichuan, "_hydrate_luxian_canonical_batch_job_or_409", hydrate
    )
    monkeypatch.setattr(
        qc_sichuan,
        "_workspace_batch_response_item",
        lambda job: {**job, "projected": True},
    )
    result = notifications._load_ready_batch_result("saved-root", "persistent-owner")
    assert seen == [("saved-root", "persistent-owner")]
    assert result["items"] == ["formal-canonical"] and result["projected"] is True

@pytest.mark.parametrize("role", ["doctor", "qc_manager"])
def test_workstation_batch_and_record_http_apply_same_visibility(storage, monkeypatch, role):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routers import medical_records_query, qc_sichuan
    from app.services.qc_workspace.canonical_result_store import keyed_ref

    service, _, _ = storage
    actor = {"id": "doc" if role == "doctor" else "owner", "roles": [role], "institute_id": "I"}
    insert_job(storage, created_by=actor["id"])
    gap = {
        "reason_code": "source_empty", "reason_label": "未读取到相关资料",
        "missing_sources": ["入院记录"], "missing_fields": ["入院记录时间"],
        "required_document_types": ["入院记录"], "trigger_reason_code": "required_field_missing",
    }
    item = legal_item()
    del item["customer_display_facts"], item["conclusion"]
    item.update(status="data_gap", result_status="data_gap", display_status="data_gap",
                is_compliant=None, reason_code="source_empty", data_gap_details=gap,
                customer_message="本次资料待核对。", findings="本次未见入院记录时间，请核对。")
    complete(storage, items=[item])
    app = FastAPI()
    app.include_router(qc_sichuan.router)
    app.include_router(medical_records_query.router)
    app.dependency_overrides[qc_sichuan.get_current_user] = lambda: actor
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: service)
    summary = {"data_quality_gap_records": 1, "data_quality_gap_count": 1, "status_counts": {"data_gap": 1}}
    monkeypatch.setattr(medical_records_query, "get_workstation_data", lambda **_: {
        "records": [{"latest_qc_summary": summary}], "qc_summary": summary,
    })
    ref = service.list_record_result_case_refs(job_id="J")[0]
    ref_id = keyed_ref("rec", ref.as_key(), hmac_key=workspace_module.customer_safe_projection_key())
    base = "/api/v1/qc/sichuan/workspace/batch-jobs/J"
    with TestClient(app) as client:
        for path in (base, f"{base}/records/{ref_id}/result", "/workstation"):
            response = client.get(path)
            assert response.status_code == 200, response.text
            data = response.json()
            if role == "doctor":
                for token in ("data_quality_gap_records", "data_gap_details", "入院记录时间", "source_empty"):
                    assert token not in response.text
                if path != "/workstation":
                    assert data["data"]["items"] == []
            elif path == "/workstation":
                assert data["qc_summary"]["data_quality_gap_records"] == 1
            else:
                row = data["data"]["items"][0]
                assert row["data_gap_details"] == gap
                assert row["conclusion"] == item["findings"]


def test_ineligible_recipient_records_skip_reason_without_marking_delivered(storage):
    """F-17: 收件人停用或失权时，不插通知、不误标 delivered，并写入可观测的 last_skip_reason。"""
    from app.services.qc_result_ready_notification import retry_pending_result_ready

    service, sessions, notifications = storage
    insert_job(storage)
    table = service._batch_job_table
    # 先用真实 INSERT 触发器制造待重投标记
    with sessions.begin() as session:
        session.execute(sa.text("""
            CREATE TRIGGER block_notice_f17 BEFORE INSERT ON notifications
            BEGIN SELECT RAISE(ABORT, '合成消息写入失败'); END
        """))
    complete(storage)
    with sessions.begin() as session:
        session.execute(sa.text("DROP TRIGGER block_notice_f17"))
        session.get(SysUser, "owner").is_active = False
        assert not retry_pending_result_ready(session, job_id="J", now=datetime(2026, 12, 1))
    with sessions.begin() as session:
        assert session.scalar(sa.text("SELECT COUNT(*) FROM notifications")) == 0
        summary = json.loads(session.scalar(sa.select(table.c.summary_json)))
        marker = summary["result_ready_pending"]["J"]
        assert marker.get("last_skip_reason") == "recipient_ineligible"
        assert int(marker.get("ineligible_attempts") or 0) >= 1
        assert "J" not in (summary.get("result_ready_delivered") or {})
        # 恢复账号权限后仍可重投成功一次
        session.get(SysUser, "owner").is_active = True
        assert retry_pending_result_ready(session, job_id="J", now=datetime(2026, 12, 2))
    assert notifications.list("owner")["total"] == 1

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
        "sqlite://", execution_options={"schema_translate_map": {"qc": None}}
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
    # 派生补跑尚未交付结果前，旧通知保持未读且指向原任务。
    assert notifications.list("owner")["total"] == 1
    assert notifications.list("owner")["unread_count"] == 1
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
    # 新一轮补跑真正交付后，旧通知保留历史行与原指向，仅退出未读。
    assert page["unread_count"] == 1
    by_id = {row["id"]: row for row in page["items"]}
    assert by_id[old]["is_read"] is True
    assert by_id[old]["record_id"] == "J"
    new_ids = [nid for nid in by_id if nid != old]
    assert len(new_ids) == 1
    assert by_id[new_ids[0]]["is_read"] is False
    assert by_id[new_ids[0]]["record_id"] == retry["id"]
    targets = {
        row["id"]: notifications.result_ready("owner", row["id"], lambda job, _: job)
        for row in page["items"]
    }
    assert targets[old] == "J"
    assert set(targets.values()) == {"J", retry["id"]}
    with sessions() as session:
        assert session.scalar(sa.select(sa.func.count()).select_from(Notification)) == 2
    notifications.mark_read("owner", old)
    assert notifications.list("owner")["unread_count"] == 1


def test_retry_failure_does_not_clear_old_unread_and_unrelated_job_stays_unread(
    storage, monkeypatch
):
    from app.services import saved_result_access

    monkeypatch.setattr(saved_result_access, "saved_result_institute_scope", lambda _: "I")
    service, sessions, notifications = storage
    insert_job(storage, job_id="J")
    complete(storage, job_id="J")
    old_id = notifications.list("owner")["items"][0]["id"]

    # 另一条无关任务完成不影响原任务未读状态。
    insert_job(storage, job_id="J_OTHER")
    complete(storage, job_id="J_OTHER")
    assert notifications.list("owner")["total"] == 2
    assert notifications.list("owner")["unread_count"] == 2

    # 补跑任务失败且无交付信封时，不得提前消除旧未读。
    retry1 = service.retry_batch_job(job_id="J", created_by="owner")
    assert retry1 and retry1["id"] != "J"
    complete(
        storage,
        job_id=retry1["id"],
        summary={
            "execution_status": "failed",
            "total_records": 1,
            "completed_rule_count": 0,
            "failed_rule_count": 1,
        },
        items=[],
        failed_records=[
            {
                "institute_id": "I",
                "patient_id": "P",
                "visit_id": "V",
                "rule_id": "LX0609-01-01-01",
                "error_phase": "execution",
            }
        ],
    )
    page_after_fail = notifications.list("owner")
    assert page_after_fail["total"] == 2
    assert page_after_fail["unread_count"] == 2
    assert next(r for r in page_after_fail["items"] if r["id"] == old_id)["is_read"] is False

    # 后续血缘轮次真正交付后，仅同血缘旧通知退出未读，无关任务保持未读。
    retry2 = service.retry_batch_job(job_id=retry1["id"], created_by="owner")
    assert retry2 and retry2["id"] not in {"J", retry1["id"]}
    complete(storage, job_id=retry2["id"])
    page_final = notifications.list("owner")
    assert page_final["total"] == 3
    assert page_final["unread_count"] == 2
    by_id = {row["id"]: row for row in page_final["items"]}
    assert by_id[old_id]["is_read"] is True
    assert by_id[old_id]["record_id"] == "J"
    unrelated = next(r for r in page_final["items"] if r["record_id"] == "J_OTHER")
    assert unrelated["is_read"] is False
    latest = next(r for r in page_final["items"] if r["record_id"] == retry2["id"])
    assert latest["is_read"] is False


@pytest.mark.parametrize("scene", ["running", "final"])
def test_partial_failed_with_deliverable_envelope_notifies_only_manager_not_doctor(
    storage, scene
):
    _, sessions, notifications = storage
    two_record_filters = json.dumps(
        {
            "rule_set_key": "luxian_0609_qc_v1",
            "rule_set_version": "2026-06-09",
            "rule_ids": ["LX0609-01-01-01"],
            "record_refs": [
                {"institute_id": "I", "patient_id": "P", "visit_id": "V"},
                {"institute_id": "I", "patient_id": "P2", "visit_id": "V2"},
            ],
        }
    )
    insert_job(
        storage,
        scene=scene,
        job_id="J_PARTIAL_MGR",
        created_by="owner",
        total_records=2,
        filters_json=two_record_filters,
    )
    complete(
        storage,
        job_id="J_PARTIAL_MGR",
        summary={
            "execution_status": "partial_failed",
            "total_records": 2,
            "success_count": 1,
            "completed_rule_count": 1,
            "failed_rule_count": 1,
        },
        items=[legal_item()],
        failed_records=[
            {
                "institute_id": "I",
                "patient_id": "P2",
                "visit_id": "V2",
                "rule_id": "LX0609-01-01-01",
                "error_phase": "execution",
            }
        ],
    )
    page = notifications.list("owner")
    assert page["total"] == page["unread_count"] == 1
    item = page["items"][0]
    assert item["record_id"] == "J_PARTIAL_MGR"
    assert item["source_key"] == SOURCE
    assert notifications.result_ready("owner", item["id"], lambda job, actor: (job, actor)) == (
        "J_PARTIAL_MGR",
        "owner",
    )
    assert notifications.list("other")["total"] == 0
    assert notifications.list("doc")["total"] == 0

    # 医生发起的部分完成任务绝不向医生生成结果就绪通知。
    insert_job(
        storage,
        scene=scene,
        job_id="J_PARTIAL_DOC",
        created_by="doc",
        total_records=2,
        filters_json=two_record_filters,
    )
    complete(
        storage,
        job_id="J_PARTIAL_DOC",
        summary={
            "execution_status": "partial_failed",
            "total_records": 2,
            "success_count": 1,
            "completed_rule_count": 1,
            "failed_rule_count": 1,
        },
        items=[legal_item()],
        failed_records=[
            {
                "institute_id": "I",
                "patient_id": "P2",
                "visit_id": "V2",
                "rule_id": "LX0609-01-01-01",
                "error_phase": "execution",
            }
        ],
    )
    assert notifications.list("doc")["total"] == 0
    with sessions() as session:
        assert session.scalar(sa.select(sa.func.count()).select_from(Notification)) == 1


@pytest.mark.parametrize(
    "mode",
    [
        "zero",
        "failed",
        "partial_failed_no_envelope",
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
    elif mode == "partial_failed_no_envelope":
        # 1 份病历 2 条规则仅完成 1 条，属于 partial_failed 但无完整病例信封，不得发通知。
        with sessions.begin() as session:
            session.execute(
                sa.update(service._batch_job_table)
                .where(service._batch_job_table.c.id == "J")
                .values(
                    filters_json=json.dumps(
                        {
                            "rule_set_key": "luxian_0609_qc_v1",
                            "rule_set_version": "2026-06-09",
                            "rule_ids": ["LX0609-01-01-01", "LX0609-01-02-01"],
                            "record_refs": [
                                {"institute_id": "I", "patient_id": "P", "visit_id": "V"}
                            ],
                        }
                    )
                )
            )
        complete(
            storage,
            summary={
                "execution_status": "partial_failed",
                "total_records": 1,
                "completed_rule_count": 1,
                "failed_rule_count": 1,
            },
            items=[legal_item()],
            failed_records=[
                {
                    "institute_id": "I",
                    "patient_id": "P",
                    "visit_id": "V",
                    "rule_id": "LX0609-01-02-01",
                    "error_phase": "execution",
                }
            ],
        )
    elif mode == "failed":
        complete(
            storage,
            summary={
                "execution_status": "failed",
                "total_records": 1,
                "completed_rule_count": 0,
                "failed_rule_count": 1,
            },
            items=[],
            failed_records=[
                {
                    "institute_id": "I",
                    "patient_id": "P",
                    "visit_id": "V",
                    "rule_id": "LX0609-01-01-01",
                    "error_phase": "execution",
                }
            ],
        )
    else:
        complete(
            storage,
            items=[] if mode == "zero" else [legal_item()],
            persist_record_envelopes=mode != "no_persist",
        )
    with sessions() as session:
        assert session.scalar(sa.select(sa.func.count()).select_from(Notification)) == 0


def test_notice_write_failure_preserves_completion_and_supports_idempotent_recovery(
    storage,
):
    """通知写入失败仅回滚嵌套保存点，保留主结果与 Canonical 信封，并支持幂等补发恢复。"""
    service, sessions, notifications = storage
    insert_job(storage)

    def fail(*_):
        raise RuntimeError("合成消息写入失败")

    sa.event.listen(Notification, "before_insert", fail)
    try:
        complete(storage)
    finally:
        sa.event.remove(Notification, "before_insert", fail)

    with sessions() as session:
        job_row = session.execute(
            sa.select(
                service._batch_job_table.c.status,
                service._batch_job_table.c.summary_json,
            ).where(service._batch_job_table.c.id == "J")
        ).mappings().one()
        assert job_row["status"] == "completed"
        summary = json.loads(job_row["summary_json"] or "{}")
        delivery = summary.get("notification_delivery") or {}
        assert delivery.get("status") == "failed"
        assert delivery.get("reason_code") == "notification_write_failed"
        assert delivery.get("retryable") is True
        assert delivery.get("failed_at")
        assert (
            session.scalar(
                sa.select(sa.func.count()).select_from(
                    service._record_result_envelope_table
                )
            )
            == 1
        )
        assert session.scalar(sa.select(sa.func.count()).select_from(Notification)) == 0

    # 故障解除后幂等恢复通知，重复调用不产生重复通知。
    assert service.retry_pending_result_ready_notification(job_id="J") is True
    assert notifications.list("owner")["total"] == 1
    assert notifications.list("owner")["unread_count"] == 1
    assert service.retry_pending_result_ready_notification(job_id="J") is False
    with sessions() as session:
        job_row = session.execute(
            sa.select(service._batch_job_table.c.summary_json).where(
                service._batch_job_table.c.id == "J"
            )
        ).mappings().one()
        summary = json.loads(job_row["summary_json"] or "{}")
        assert (summary.get("notification_delivery") or {}).get("status") == "delivered"
        assert session.scalar(sa.select(sa.func.count()).select_from(Notification)) == 1


def test_main_transaction_commit_failure_rolls_back_completion_envelopes_and_notice(
    storage, monkeypatch
):
    """主事务提交异常时，任务状态、Canonical 信封与通知必须整事务一起回滚。"""
    service, sessions, _ = storage
    insert_job(storage)

    def failing_session():
        session = sessions()
        orig_commit = session.commit

        def broken_commit():
            raise RuntimeError("合成主事务提交失败")

        session.commit = broken_commit
        session._orig_commit = orig_commit
        return session

    attempt = service.mark_batch_job_running(job_id="J")
    assert isinstance(attempt, str)
    monkeypatch.setattr(workspace_module, "_session", failing_session)
    with pytest.raises(RuntimeError, match="合成主事务提交失败"):
        service.complete_batch_job(
            job_id="J",
            attempt_filters_json=attempt,
            summary={
                "execution_status": "completed",
                "total_records": 1,
                "success_count": 1,
            },
            items=[legal_item()],
            failed_records=[],
        )
    monkeypatch.setattr(workspace_module, "_session", sessions)

    with sessions() as session:
        assert (
            session.scalar(
                sa.select(service._batch_job_table.c.status).where(
                    service._batch_job_table.c.id == "J"
                )
            )
            == "running"
        )
        assert (
            session.scalar(
                sa.select(sa.func.count()).select_from(
                    service._record_result_envelope_table
                )
            )
            == 0
        )
        assert session.scalar(sa.select(sa.func.count()).select_from(Notification)) == 0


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


def test_notification_route_allows_partial_failed_with_envelope_and_blocks_invalid_or_doctor(
    storage, monkeypatch
):
    """通知结果路由允许管理员读取有信封的 partial_failed 任务，拒绝医生、纯失败、已取消与无信封任务。"""
    from app.routers import notifications as notifications_router
    from app.routers import qc_sichuan

    service, sessions, notification_service = storage
    two_record_filters = json.dumps(
        {
            "rule_set_key": "luxian_0609_qc_v1",
            "rule_set_version": "2026-06-09",
            "rule_ids": ["LX0609-01-01-01"],
            "record_refs": [
                {"institute_id": "I", "patient_id": "P", "visit_id": "V"},
                {"institute_id": "I", "patient_id": "P2", "visit_id": "V2"},
            ],
        }
    )
    insert_job(
        storage,
        job_id="J_ROUTE_PARTIAL",
        created_by="owner",
        total_records=2,
        filters_json=two_record_filters,
    )
    complete(
        storage,
        job_id="J_ROUTE_PARTIAL",
        summary={
            "execution_status": "partial_failed",
            "total_records": 2,
            "success_count": 1,
            "completed_rule_count": 1,
            "failed_rule_count": 1,
        },
        items=[legal_item()],
        failed_records=[
            {
                "institute_id": "I",
                "patient_id": "P2",
                "visit_id": "V2",
                "rule_id": "LX0609-01-01-01",
                "error_phase": "execution",
            }
        ],
    )
    notice_id = notification_service.list("owner")["items"][0]["id"]

    # 使用真实 SQLite 服务实例替代路由内新建的只读服务，校验真实 Canonical 信封与投影路径。
    monkeypatch.setattr(
        workspace_module, "CustomQCWorkspaceService", lambda *, readonly=True: service
    )
    monkeypatch.setattr(
        qc_sichuan,
        "_workspace_batch_response_item",
        lambda job: {**job, "projected": True},
    )

    loaded = notification_service.result_ready(
        "owner", notice_id, notifications_router._load_ready_batch_result
    )
    assert loaded["id"] == "J_ROUTE_PARTIAL"
    assert loaded["projected"] is True
    assert len(loaded["items"]) == 1

    # 医生调用同一通知结果读取必须拒绝。
    with pytest.raises(RectificationError):
        notification_service.result_ready(
            "doc", notice_id, notifications_router._load_ready_batch_result
        )

    # 纯失败、已取消及无信封的 partial_failed 任务必须被 _load_ready_batch_result 拒绝。
    insert_job(storage, job_id="J_ROUTE_FAILED", created_by="owner")
    complete(
        storage,
        job_id="J_ROUTE_FAILED",
        summary={
            "execution_status": "failed",
            "total_records": 1,
            "completed_rule_count": 0,
            "failed_rule_count": 1,
        },
        items=[],
        failed_records=[
            {
                "institute_id": "I",
                "patient_id": "P",
                "visit_id": "V",
                "rule_id": "LX0609-01-01-01",
                "error_phase": "execution",
            }
        ],
    )
    with pytest.raises(RectificationError):
        notifications_router._load_ready_batch_result("J_ROUTE_FAILED", "owner")

    insert_job(storage, job_id="J_ROUTE_CANCELED", created_by="owner")
    service.mark_batch_job_running(job_id="J_ROUTE_CANCELED")
    service.cancel_batch_job(job_id="J_ROUTE_CANCELED", created_by="owner")
    with pytest.raises(RectificationError):
        notifications_router._load_ready_batch_result("J_ROUTE_CANCELED", "owner")

    insert_job(
        storage,
        job_id="J_ROUTE_PARTIAL_NO_ENV",
        created_by="owner",
        filters_json=json.dumps(
            {
                "rule_set_key": "luxian_0609_qc_v1",
                "rule_set_version": "2026-06-09",
                "rule_ids": ["LX0609-01-01-01", "LX0609-01-02-01"],
                "record_refs": [
                    {"institute_id": "I", "patient_id": "P", "visit_id": "V"}
                ],
            }
        ),
    )
    complete(
        storage,
        job_id="J_ROUTE_PARTIAL_NO_ENV",
        summary={
            "execution_status": "partial_failed",
            "total_records": 1,
            "completed_rule_count": 1,
            "failed_rule_count": 1,
        },
        items=[legal_item()],
        failed_records=[
            {
                "institute_id": "I",
                "patient_id": "P",
                "visit_id": "V",
                "rule_id": "LX0609-01-02-01",
                "error_phase": "execution",
            }
        ],
    )
    with pytest.raises(RectificationError):
        notifications_router._load_ready_batch_result("J_ROUTE_PARTIAL_NO_ENV", "owner")

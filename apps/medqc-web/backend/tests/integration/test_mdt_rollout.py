"""院科灰度、停用、历史读取与重新启用。使用新建隔离合成库。"""

import asyncio
import json

import pytest
from sqlalchemy import text

from app.services import doctor_case_scope
from app.services.mdt_material import context, export, worker
from app.services.mdt_material.repository import MaterialRepository
from tests.integration.test_mdt_review import (  # noqa: F401
    CASE,
    DIRECTOR,
    EDIT,
    PATH,
    ROOT,
    SUMMARY,
    data,
    environment,
    events,
    generate,
    panorama_env,
    pg,
    prepared,
    pytestmark,
)

SCOPE = "MEDQC_MDT_ROLLOUT"


def test_invalid_configuration_keeps_authorized_draft_read_only(environment, monkeypatch, pg):  # noqa: F811
    client, body, model, _, queue = environment
    ref = client.post(ROOT, params=CASE, json=body).json()["data"]
    assert asyncio.run(worker.run_lease(queue, queue.claim()))
    url = ROOT + "/" + ref["material_id"]
    before = len(model.prompts)
    monkeypatch.delenv(SCOPE)
    for invalid in (
        None,
        "",
        "{}",
        "[]",
        '{"H-A":"内科"}',
        '{"H-A":["*","外科"]}',
        '{"*":["*"]}',
        '{"H-A":[],"H-A":["*"]}',
        '{"H-A":["内科"],"H-B":[1]}',
    ):
        if invalid is not None:
            monkeypatch.setenv(SCOPE, invalid)
        assert data(client.get(PATH, params=CASE))["history_only"]
        assert client.post(ROOT, params=CASE, json=body).status_code == 403
    assert len(model.prompts) == before
    assert data(client.get(ROOT, params=CASE))["materials"][0]["material_id"] == ref["material_id"]
    assert data(client.get(url, params=CASE))["history_only"]
    assert client.get(url, params=CASE, headers=DIRECTOR).status_code == 404
    assert events(pg, url)[-1] == ("view", "doctor-a")


def test_preview_audits_only_the_delivered_draft_revision(generate, environment, pg, monkeypatch):  # noqa: F811
    client = environment[0]
    url = generate()
    edited = data(client.patch(url + SUMMARY, params=CASE, json={**EDIT, "revision": 1}))
    monkeypatch.setenv("MEDQC_MDT_REVIEW_ENABLED", "0")

    def views():
        with pg.connect() as conn:
            return conn.execute(
                text("""
                    SELECT operator,payload_json FROM qc.mdt_material_event
                    WHERE material_id=:id AND event_type='view'
                """),
                {"id": edited["material_id"]},
            ).all()

    assert not views()
    for count, history in enumerate((False, True), start=1):
        if history:
            monkeypatch.setenv(SCOPE, "{}")
        preview = data(client.get(url, params=CASE))
        assert preview["history_only"] is history and preview["revision"] == edited["revision"]
        assert client.get(url, params=CASE, headers=DIRECTOR).status_code == 404
        assert views() == [("doctor-a", {"revision": edited["revision"]})] * count

        # 模拟读取后版本改变、历史稿保存的病例三键不一致。两者都不得记作成功查看。
        read = MaterialRepository.get_material

        def invalid(self, *args, **kwargs):
            row = read(self, *args, **kwargs)
            if history:
                row["inputs_json"]["patient_id"] = "other"
            else:
                row["revision"] -= 1
            return row

        with monkeypatch.context() as patch:
            patch.setattr(MaterialRepository, "get_material", invalid)
            assert client.get(url, params=CASE).status_code == 409
        assert len(views()) == count


def test_preview_rechecks_access_after_source_read(generate, environment, pg, monkeypatch):  # noqa: F811
    client = environment[0]
    url = generate()
    monkeypatch.setenv("MEDQC_MDT_REVIEW_ENABLED", "0")
    read = context.revalidate

    def revoke(*args, **kwargs):
        ctx = read(*args, **kwargs)
        monkeypatch.setattr(doctor_case_scope, "resolve_case_access_scope", lambda *a, **kw: None)
        return ctx

    monkeypatch.setattr(context, "revalidate", revoke)
    assert client.get(url, params=CASE).status_code == 403
    assert ("view", "doctor-a") not in events(pg, url)


def test_scope_rechecked_inside_review_transaction(generate, environment, monkeypatch, pg):  # noqa: F811
    client = environment[0]
    url = generate()
    view = data(client.get(url, params=CASE))
    revalidate = context.revalidate

    def close(*args, **kwargs):
        ctx = revalidate(*args, **kwargs)
        monkeypatch.setenv(SCOPE, "{}")
        return ctx

    monkeypatch.setattr(context, "revalidate", close)
    response = client.post(url + "/review", params=CASE, json={"revision": view["revision"]})
    assert response.status_code == 403
    assert ("review", "doctor-a") not in events(pg, url)
    assert data(client.get(url, params=CASE))["status"] == "draft"


def test_history_scope_never_depends_on_invited_departments(generate, environment, monkeypatch, pg):  # noqa: F811
    client, body, *_ = environment
    monkeypatch.setenv("MEDQC_MDT_EXPORT_ENABLED", "1")
    url = generate()
    view = data(client.get(url, params=CASE))
    revision = {"revision": view["revision"]}
    with monkeypatch.context() as patch:
        patch.setenv(SCOPE, '{"H-A":["外科"],"H-B":["内科"]}')
        patch.setattr(context, "read_case", lambda **kw: pytest.fail("停用时不应重新取材"))
        assert data(client.get(PATH, params=CASE)) == {
            "history_only": True,
            "generation_enabled": False,
            "review_enabled": True,
        }
        recent = data(client.get(ROOT, params=CASE))
        assert recent["history_only"] and recent["materials"][0]["material_id"] == view["material_id"]
        for headers in (None, DIRECTOR):
            history = data(client.get(url, params=CASE, headers=headers))
            assert history["history_only"] and not any(history["permissions"].values())
            assert not history["block_actions"] and history["content_json"] == view["content_json"]
        assert client.get(url, params=dict(CASE, institute_id="H-B")).status_code == 403
        assert client.get(url, params=CASE, headers={"Authorization": "Bearer admin-u"}).status_code == 403
        assert client.post(ROOT, json=dict(body, departments=["外科"]), params=CASE).status_code == 403
        hints = dict(body, confirmed=False, discussion_points=[])
        assert client.post(ROOT + "/suggestions", params=CASE, json=hints).status_code == 403
        assert client.get(url + "/evidence", params=dict(CASE, fact_ids="F001")).status_code == 403
        assert client.get(url + "/replay-comparison", params=CASE).status_code == 403
        assert client.patch(url + SUMMARY, params=CASE, json={**EDIT, **revision}).status_code == 403
        assert client.post(url + "/review", params=CASE, json=revision).status_code == 403
    assert events(pg, url).count(("view", "doctor-a")) == 2
    monkeypatch.setenv(SCOPE, '{"H-A":["*"]}')
    signed = data(client.post(url + "/review", params=CASE, json=revision))
    assert signed["permissions"]["can_export"]
    revision = {"revision": signed["revision"]}
    query = dict(CASE, format="text", **revision)
    monkeypatch.setenv(SCOPE, "{}")
    assert client.get(url + "/export", params=query).status_code == 403
    assert client.post(url + "/archive", params=CASE, json=revision, headers=DIRECTOR).status_code == 403
    history = data(client.get(url, params=CASE))
    assert history["status"] == "reviewed" and not any(history["permissions"].values())
    monkeypatch.setenv(SCOPE, '{"H-A":["内科"]}')
    assert client.get(url + "/export", params=query).status_code == 200


def test_close_while_rendering_keeps_signature_and_audits_failure(generate, environment, pg, monkeypatch):  # noqa: F811
    client = environment[0]
    monkeypatch.setenv("MEDQC_MDT_EXPORT_ENABLED", "1")
    url = generate()
    view = data(client.get(url, params=CASE))
    signed = data(client.post(url + "/review", params=CASE, json={"revision": view["revision"]}))

    def close(*args):
        monkeypatch.setenv(SCOPE, "{}")
        return b"DO-NOT-DELIVER"

    monkeypatch.setattr(export, "render_export", close)
    query = dict(CASE, format="text", revision=signed["revision"])
    response = client.get(url + "/export", params=query)
    assert response.status_code == 403 and b"DO-NOT-DELIVER" not in response.content
    assert events(pg, url)[-1] == ("export_failed", "doctor-a")


@pytest.mark.parametrize("stage", ["queued", "extract", "draft"])
def test_close_during_generation_drops_unsaved_result(environment, monkeypatch, stage):  # noqa: F811
    client, body, model, _, queue = environment
    ref = client.post(ROOT, params=CASE, json=body).json()["data"]
    lease = queue.claim()
    original = model.generate

    async def change(*args, **kwargs):
        result = await original(*args, **kwargs)
        if json.loads(model.prompts[-1])["stage"] == stage:
            monkeypatch.setenv(SCOPE, "{}")
        return result

    monkeypatch.setattr(model, "generate", change)
    if stage == "queued":
        monkeypatch.setenv(SCOPE, "{}")
    assert not asyncio.run(worker.run_lease(queue, lease))
    stages_called = [json.loads(p)["stage"] for p in model.prompts]
    if stage == "queued":
        assert stages_called == []
    elif stage == "extract":
        assert stages_called == ["extract"]
    else:
        assert stages_called[-1] == "draft" and all(s == "extract" for s in stages_called[:-1])
    with queue.engine.connect() as conn:
        row = conn.execute(
            text("SELECT status,error_code,content_json FROM qc.mdt_material WHERE material_id=:id"),
            {"id": ref["material_id"]},
        ).one()
        assert row.status == "failed" and row.error_code == "access_revoked" and not row.content_json
    assert not data(client.get(PATH, params=CASE))["review_enabled"]
    recent = data(client.get(ROOT, params=CASE))
    assert recent["history_only"]
    assert all(
        row["status"] == "draft" and row["material_id"] != ref["material_id"] for row in recent["materials"]
    )


def test_external_switch_reloaded_by_api_and_consumer(environment, monkeypatch, tmp_path):  # noqa: F811
    client, body, model, _, queue = environment
    policy = tmp_path / "mdt-rollout.json"
    monkeypatch.setenv(SCOPE, "@" + str(policy))
    assert data(client.get(PATH, params=CASE))["history_only"]
    policy.write_text('{"H-A":["内科"]}', encoding="utf-8")
    assert client.post(ROOT, params=CASE, json=body).status_code == 202
    lease = queue.claim()
    policy.write_text("{}", encoding="utf-8")
    assert data(client.get(PATH, params=CASE))["history_only"]
    assert not asyncio.run(worker.run_lease(queue, lease))
    assert not model.prompts
    policy.write_text('{"H-A":["内科"]}', encoding="utf-8")
    assert data(client.get(PATH, params=CASE))["generation_enabled"]


@pytest.mark.parametrize("stage", ["before_suggest", "after_suggest", "before_queue"])
def test_account_rechecked_after_slow_reads(environment, monkeypatch, stage):  # noqa: F811
    client, body, model, _, queue = environment

    def revoke():
        monkeypatch.setattr(doctor_case_scope, "resolve_case_access_scope", lambda *a, **kw: None)

    if stage == "after_suggest":
        original = model.generate

        async def generate_then_revoke(*args, **kw):
            result = await original(*args, **kw)
            revoke()
            return result

        monkeypatch.setattr(model, "generate", generate_then_revoke)
    else:
        read = context.revalidate

        def read_then_revoke(*args, **kw):
            ctx = read(*args, **kw)
            revoke()
            return ctx

        monkeypatch.setattr(context, "revalidate", read_then_revoke)
    if stage == "before_queue":
        response = client.post(ROOT, params=CASE, json=body)
    else:
        response = client.post(
            ROOT + "/suggestions", params=CASE, json=dict(body, confirmed=False, discussion_points=[])
        )
    assert response.status_code == 403 and "sources" not in response.text
    assert len(model.prompts) == int(stage == "after_suggest")
    assert queue.claim() is None


def test_older_history_remains_reachable_without_expanding_authorship(generate, environment, monkeypatch):  # noqa: F811
    client = environment[0]
    mine = [generate().rsplit("/", 1)[-1] for _ in range(11)]
    other = generate(headers=DIRECTOR).rsplit("/", 1)[-1]
    monkeypatch.setenv(SCOPE, "{}")
    for review in ("1", "0"):
        monkeypatch.setenv("MEDQC_MDT_REVIEW_ENABLED", review)
        first = data(client.get(ROOT, params=CASE))
        assert [r["material_id"] for r in first["materials"]] == mine[:0:-1]
        cursor = first["next_before_version"]
        assert cursor == first["materials"][-1]["version"]
        older = data(client.get(ROOT, params=dict(CASE, before_version=cursor)))
        assert older["materials"][0]["material_id"] == mine[0]
        assert all(r["version"] < cursor and r["material_id"] != other for r in older["materials"])
        assert client.get(ROOT + "/" + other, params=CASE).status_code == 404
    assert client.get(ROOT, params=dict(CASE, before_version=0)).status_code == 422
    monkeypatch.setenv(SCOPE, '{"H-A":["内科"]}')
    resumed = data(client.get(ROOT, params=dict(CASE, before_version=cursor)))
    assert not resumed["history_only"] and resumed["next_before_version"] is None
    assert resumed["materials"][0]["material_id"] == mine[-1]

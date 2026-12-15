"""从阶段二真实保存的合成稿出发，验证逐句核对、签署与审计的事务边界。"""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import text

from app.services import doctor_case_scope
from app.services.mdt_material import context, review_evidence, worker
from tests.integration.test_mdt_generation import (  # noqa: F401
    CASE,
    PATH,
    ROOT,
    environment,
    panorama_env,
    pg,
    prepared,
    pytestmark,
)

DIRECTOR = {"Authorization": "Bearer dept-dir"}
SIGNERS = '{"H-A":["doctor-a"]}'
EDIT = {"action": "edit", "text": "合成甲待排。"}
SUMMARY = "/blocks/b-summary-1"


def data(response):
    assert response.status_code == 200, response.text
    assert "no-store" in response.headers["cache-control"]
    return response.json()["data"]


def events(engine, url):
    with engine.connect() as conn:
        rows = conn.execute(
            text("""
                SELECT event_type, operator, payload_json FROM qc.mdt_material_event
                WHERE material_id=:id ORDER BY created_at
            """),
            {"id": url.rsplit("/", 1)[-1]},
        ).all()
    for row in rows:
        assert all(s not in str(row.payload_json) for s in ("合成甲", "SYN-B-ANSWER", "测试姓名", "38%"))
    return [(row.event_type, row.operator) for row in rows]


@pytest.fixture
def generate(environment, monkeypatch):  # noqa: F811
    client, body, model, _, queue = environment
    monkeypatch.setenv("MEDQC_MDT_REVIEW_ENABLED", "1")
    monkeypatch.setenv("MEDQC_MDT_ATTENDING_IDS", SIGNERS)
    monkeypatch.delenv("MEDQC_MDT_REQUIRE_DIRECTOR_REVIEW", raising=False)

    load = context.load_current_documents

    def documents(**kwargs):
        docs = load(**kwargs)["documents"]
        return {
            "documents": [
                dict(doc, content="多学科会诊。会诊意见：SYN-B-ANSWER") if doc["document_id"] == "B" else doc
                for doc in docs
            ]
        }

    monkeypatch.setattr(context, "load_current_documents", documents)
    monkeypatch.setattr(review_evidence, "load_current_documents", documents)
    monkeypatch.setattr(review_evidence, "read_scope", context.read_scope)
    calls = 0

    def submit(*, headers=None):
        nonlocal calls
        initial = data(client.get(PATH, params=CASE, headers=headers))
        request = {**body, "source_content_hash": initial["source_content_hash"]}
        response = client.post(ROOT, params=CASE, json=request, headers=headers)
        assert response.status_code == 202, response.text
        ref = response.json()["data"]
        lease = queue.claim()
        assert lease.job_id == ref["job_id"]
        assert asyncio.run(worker.run_lease(queue, lease))
        calls = len(model.prompts)
        return ROOT + "/" + ref["material_id"]

    yield submit
    assert len(model.prompts) == calls


@pytest.fixture
def draft(generate, environment):  # noqa: F811
    client = environment[0]
    url = generate()
    return client, url, data(client.get(url, params=CASE))


def test_evidence_and_replay_are_separate_case_scoped_reads(draft, pg):  # noqa: F811
    client, url, view = draft
    assert view["status"] == "draft" and view["permissions"]["can_compare"]
    assert not {"evidence_json", "inputs_json", "model_info_json"} & view.keys()
    assert "SYN-B-ANSWER" not in str(view)
    evidence = url + "/evidence"
    replay = url + "/replay-comparison"
    refs = {"fact_ids": "F001,X01"}
    for route, params in ((url, {}), (evidence, refs), (replay, {})):
        outside = {**CASE, **params, "patient_id": "P-otherdept", "visit_id": "V-otherdept"}
        assert client.get(route, params=outside, headers=DIRECTOR).status_code == 403
        # 同科主任对两个病例均有权，仍不得以另一病例的三键获取此稿。
        other = {**CASE, **params, "patient_id": "P-colleague", "visit_id": "V-colleague"}
        assert client.get(route, params=other, headers=DIRECTOR).status_code == 404
        denied = client.get(route, params={**CASE, **params}, headers={"Authorization": "Bearer admin-u"})
        assert denied.status_code == 403
    response = client.get(evidence, params={**CASE, **refs})
    assert "SYN-B-ANSWER" not in response.text and "SYN-DISCHARGE-DX" not in response.text
    items = {item["fact_id"]: item for item in data(response)["items"]}
    assert set(items) == {"F001", "X01"}
    assert "合成甲" in items["F001"]["quote"] and "38%" in items["X01"]["quote"]
    for item in items.values():
        assert item["available"] and item["source"] and item["time"]
        assert {"before", "after"} <= item.keys()
    comparison = data(client.get(replay, params=CASE))
    assert comparison["source"] and comparison["time"]
    assert "SYN-B-ANSWER" in comparison["text"] and "SYN-DISCHARGE-DX" not in comparison["text"]
    log = events(pg, url)
    for action in ("view", "evidence", "replay_comparison"):
        assert log.count((action, "doctor-a")) == 1


def test_access_revoked_after_loading_is_rechecked_before_signing(draft, monkeypatch, pg):  # noqa: F811
    client, url, view = draft
    revalidate = context.revalidate

    def revoke_after_read(*args, **kwargs):
        ctx = revalidate(*args, **kwargs)
        # 请求进入时仍有临床职责，在取材完成后将内存授权表中的账号切换为管理角色。
        with doctor_case_scope.SessionLocal() as session:
            actor = session.get(doctor_case_scope.SysUser, "doctor-a")
            actor.role = "admin"
            actor.roles_json = json.dumps(["admin"])
            session.commit()
        return ctx

    monkeypatch.setattr(context, "revalidate", revoke_after_read)
    response = client.post(url + "/review", params=CASE, json={"revision": view["revision"]})
    assert response.status_code == 403
    assert ("review", "doctor-a") not in events(pg, url)
    with pg.connect() as conn:
        row = conn.execute(
            text("SELECT status,revision,reviewed_by FROM qc.mdt_material WHERE material_id=:id"),
            {"id": view["material_id"]},
        ).one()
    assert (row.status, row.revision, row.reviewed_by) == ("draft", view["revision"], None)


def test_source_revision_prevents_signing_or_mixing_evidence(draft, environment):  # noqa: F811
    client, url, original = draft
    environment[3]["conclusion"] = "合成修订结论"
    stale = data(client.get(url, params=CASE))
    assert stale["source_outdated"] and stale["blockers"]
    assert not stale["permissions"]["can_edit"] and not stale["permissions"]["can_review"]
    assert stale["content_json"] == original["content_json"]
    assert client.get(url + "/evidence", params={**CASE, "fact_ids": "X01"}).status_code == 409
    assert client.get(url + "/replay-comparison", params=CASE).status_code == 409
    revision = {"revision": original["revision"]}
    assert client.post(url + "/review", params=CASE, json=revision).status_code == 409


def test_untrusted_input_and_disabled_review_cannot_change_the_draft(draft, monkeypatch):
    client, url, view = draft
    revision = {"revision": view["revision"]}
    for forged in (
        {"status": "reviewed"},
        {"reviewed_by": "dept-dir"},
        {"pending_director": False},
        {"revision": True},
        {"blockers": []},
    ):
        assert client.post(url + "/review", params=CASE, json={**revision, **forged}).status_code == 422
    for extra in ({"fact_ids": ["X01"]}, {"verification_issues": []}, {"text": "  "}):
        rejected = client.patch(url + SUMMARY, params=CASE, json={**revision, **EDIT, **extra})
        assert rejected.status_code == 422
    other = {**CASE, "patient_id": "P-colleague", "visit_id": "V-colleague"}
    assert client.post(url + "/review", params=other, headers=DIRECTOR, json=revision).status_code == 404
    assert client.get(url + "/export", params={**CASE, "format": "text"}).status_code in (403, 404, 409)
    monkeypatch.delenv("MEDQC_MDT_REVIEW_ENABLED")
    assert client.post(url + "/review", params=CASE, json=revision).status_code == 404
    assert client.patch(url + SUMMARY, params=CASE, json={**revision, **EDIT}).status_code == 404
    assert client.get(url + "/evidence", params={**CASE, "fact_ids": "F001"}).status_code == 404
    assert client.get(url + "/replay-comparison", params=CASE).status_code == 404
    assert client.get(url, params=CASE, headers=DIRECTOR).status_code == 404
    fallback = data(client.get(url, params=CASE))
    assert fallback["revision"] == view["revision"] and fallback["content_json"] == view["content_json"]


def test_edits_revalidate_and_confirm_one_issue_at_a_time(draft, pg):  # noqa: F811
    client, url, original = draft
    stale = {"revision": original["revision"]}

    def patch(view, action, **params):
        body = {"revision": view["revision"], "action": action, **params}
        return client.patch(url + SUMMARY, params=CASE, json=body)

    directive = data(patch(original, "edit", text="合成甲应立即治疗。"))
    assert directive["revision"] == original["revision"] + 1
    assert "directive_unverified" in directive["content_json"]["summary"][0]["verification_issues"]
    assert directive["blockers"] and directive["stats_json"]["pending_count"] == 1
    assert patch(directive, "confirm", issue="directive_unverified").status_code == 422
    assert patch(original, "delete").status_code == 409
    assert client.post(url + "/review", params=CASE, json=stale).status_code == 409
    multi = data(patch(directive, "edit", text="合成甲数值 73%，偏高。"))
    assert set(multi["content_json"]["summary"][0]["verification_issues"]) == {
        "number_unverified",
        "wording_unverified",
    }
    partial = data(patch(multi, "confirm", issue="number_unverified"))
    assert partial["stats_json"]["pending_count"] == 1
    assert partial["content_json"]["summary"][0]["verification_issues"] == ["wording_unverified"]
    blocked = client.post(url + "/review", params=CASE, json={"revision": partial["revision"]})
    assert blocked.status_code == 409
    corrected = data(patch(partial, "edit", text=EDIT["text"]))
    assert corrected["stats_json"]["pending_count"] == 0 and not corrected["blockers"]
    assert data(client.get(url, params=CASE))["content_json"] == corrected["content_json"]
    log = events(pg, url)
    assert log.count(("edit", "doctor-a")) == 3 and log.count(("confirm", "doctor-a")) == 1
    assert ("review", "doctor-a") not in log


def test_unread_alert_blocks_review_and_ack_does_not_rehabilitate_evidence(
    generate,
    environment,  # noqa: F811
    monkeypatch,
    pg,  # noqa: F811
):
    client, _, model, report, _ = environment
    load = context.load_sources
    respond = model.generate

    def conflicting_exams(**params):
        sources = load(**params)
        for key, result in (("x2", "阴性"), ("x3", "阳性")):
            sources.exams.append(dict(report, record_id=key, exam_name="合成检查", conclusion=result))
        return sources

    async def answer(prompt, **options):
        response = await respond(prompt, **options)
        request = json.loads(prompt)
        if request["stage"] == "draft":
            (alert,) = request["nominations"]["anomalies"]
            message = response["choices"][0]["message"]
            payload = json.loads(message["content"])
            suspect = alert["suspect_refs"][0]
            payload["key_findings"] = [{"text": "阴性", "fact_ids": [suspect]}]
            payload["data_alerts"] = [
                dict(alert=alert["alert_id"], is_error=True, text="阴性", reason="待核对", fact_ids=[suspect])
            ]
            message["content"] = json.dumps(payload)
        return response

    monkeypatch.setattr(context, "load_sources", conflicting_exams)
    monkeypatch.setattr(model, "generate", answer)
    url = generate()
    view = data(client.get(url, params=CASE))
    assert view["stats_json"]["unread_alerts"] == 1
    (alert,) = view["content_json"]["data_alerts"]
    (suspect,) = view["content_json"]["key_findings"]
    assert "citation_unverified" in suspect["verification_issues"]
    # 先删疑错依据，确保只剩未阅错误时仍不能签署。
    deleted = data(
        client.patch(
            url + "/blocks/" + suspect["block_id"],
            params=CASE,
            json={"revision": view["revision"], "action": "delete"},
        )
    )
    assert not deleted["content_json"]["key_findings"]
    assert deleted["stats_json"]["pending_count"] == 0 and deleted["blockers"]
    revision = {"revision": deleted["revision"]}
    assert client.post(url + "/review", params=CASE, json=revision).status_code == 409
    ack = client.post(url + "/alerts/acknowledge", params=CASE, json={**revision, "alert_id": alert["alert"]})
    acknowledged = data(ack)
    assert acknowledged["stats_json"]["unread_alerts"] == 0 and not acknowledged["blockers"]
    assert ("delete", "doctor-a") in events(pg, url)
    # 同一取材生成第二版，先已阅，正文仍不得恢复疑错依据。
    url = generate()
    view = data(client.get(url, params=CASE))
    ack = data(
        client.post(
            url + "/alerts/acknowledge",
            params=CASE,
            json={"revision": view["revision"], "alert_id": alert["alert"]},
        )
    )
    assert ack["stats_json"]["unread_alerts"] == 0 and ack["stats_json"]["pending_count"] == 1
    assert "citation_unverified" in ack["content_json"]["key_findings"][0]["verification_issues"]
    assert not ack["block_actions"][suspect["block_id"]]["confirmable_issues"]
    assert ("acknowledge", "doctor-a") in events(pg, url)


def test_title_mapping_is_required_and_does_not_grant_access_to_other_authors(draft, monkeypatch, generate):
    client, url, original = draft
    assert original["permissions"]["can_review"]
    for value in ("", '{"H-B":["doctor-a"]}', "broken"):
        monkeypatch.setenv("MEDQC_MDT_ATTENDING_IDS", value)
        assert not data(client.get(url, params=CASE))["permissions"]["can_review"]
        review = client.post(url + "/review", params=CASE, json={"revision": original["revision"]})
        assert review.status_code == 403
    director = data(client.get(url, params=CASE, headers=DIRECTOR))
    assert director["permissions"]["can_review"]
    signed = client.post(
        url + "/review", params=CASE, headers=DIRECTOR, json={"revision": director["revision"]}
    )
    assert data(signed)["status"] == "reviewed"
    monkeypatch.setenv("MEDQC_MDT_ATTENDING_IDS", SIGNERS)
    other = generate(headers=DIRECTOR)
    assert client.get(other, params=CASE).status_code == 404
    assert client.post(other + "/review", params=CASE, json={"revision": 1}).status_code == 404


def test_pending_director_signature_locks_content_and_requires_a_different_director(
    draft,
    monkeypatch,
    pg,  # noqa: F811
):
    client, url, view = draft
    monkeypatch.setenv("MEDQC_MDT_REQUIRE_DIRECTOR_REVIEW", "1")
    first = data(client.post(url + "/review", params=CASE, json={"revision": view["revision"]}))
    assert first["status"] == "draft" and first["pending_director"]
    assert first["first_signed_at"] and not first["reviewed_at"]
    assert not first["permissions"]["can_edit"] and not first["permissions"]["can_review"]
    revision = {"revision": first["revision"]}
    assert client.patch(url + SUMMARY, params=CASE, json={**revision, **EDIT}).status_code == 409
    assert client.post(url + "/review", params=CASE, json=revision).status_code == 403
    assert client.post(url + "/archive", params=CASE, json=revision, headers=DIRECTOR).status_code == 409
    director = data(client.get(url, params=CASE, headers=DIRECTOR))
    assert director["permissions"]["can_review"] and not director["permissions"]["can_edit"]
    signed = data(client.post(url + "/review", params=CASE, json=revision, headers=DIRECTOR))
    assert signed["status"] == "reviewed" and signed["reviewed_at"] and not signed["pending_director"]
    assert signed["first_signed_at"] == first["first_signed_at"]
    assert signed["content_json"] == view["content_json"]
    log = events(pg, url)
    assert log.count(("first_review", "doctor-a")) == 1
    assert log.count(("review", "dept-dir")) == 1


def test_director_cannot_countersign_own_first_signature(draft, monkeypatch):
    client, url, view = draft
    monkeypatch.setenv("MEDQC_MDT_REQUIRE_DIRECTOR_REVIEW", "1")
    first = data(
        client.post(url + "/review", params=CASE, headers=DIRECTOR, json={"revision": view["revision"]})
    )
    assert first["pending_director"]
    revision = {"revision": first["revision"]}
    assert client.post(url + "/review", params=CASE, headers=DIRECTOR, json=revision).status_code == 403
    assert client.post(url + "/review", params=CASE, json=revision).status_code == 403


def test_first_signature_binds_revision_and_body_even_after_switch_change(draft, monkeypatch, pg):  # noqa: F811
    client, url, view = draft
    monkeypatch.setenv("MEDQC_MDT_REQUIRE_DIRECTOR_REVIEW", "1")
    first = data(client.post(url + "/review", params=CASE, json={"revision": view["revision"]}))
    monkeypatch.delenv("MEDQC_MDT_REQUIRE_DIRECTOR_REVIEW")
    recent = data(client.get(ROOT, params=CASE, headers=DIRECTOR))["materials"]
    material = next(item for item in recent if item["material_id"] == view["material_id"])
    assert material["pending_director"] and material["review_enabled"]
    with pg.begin() as conn:
        conn.execute(
            text("""
            UPDATE qc.mdt_material SET content_json=jsonb_set(content_json,'{title,text}','"合成篡改"')
            WHERE material_id=:id
        """),
            {"id": view["material_id"]},
        )
    result = client.post(url + "/review", params=CASE, json={"revision": first["revision"]}, headers=DIRECTOR)
    assert result.status_code == 409
    assert ("review", "dept-dir") not in events(pg, url)


def test_regeneration_preserves_adopted_question_provenance(generate, environment):  # noqa: F811
    client, body, *_ = environment
    body["discussion_points"] = [{"origin": "ai", "text": "医生修改后的问题", "ai_original": "最初的建议"}]
    url = generate()
    view = data(client.get(url, params=CASE))
    assert view["content_json"]["discussion_points"] == body["discussion_points"]
    assert "inputs_json" not in view


def test_concurrent_review_commits_once_then_archive_is_read_only(draft, pg, monkeypatch):  # noqa: F811
    client, url, view = draft
    start = Barrier(2)

    def sign(headers):
        start.wait(timeout=10)
        return client.post(url + "/review", params=CASE, headers=headers, json={"revision": view["revision"]})

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(sign, [None, DIRECTOR]))
    assert sorted(r.status_code for r in responses) == [200, 409]
    signer = "doctor-a" if responses[0].status_code == 200 else "dept-dir"
    reviewed = data(client.get(url, params=CASE))
    assert reviewed["status"] == "reviewed" and reviewed["revision"] == view["revision"] + 1
    assert reviewed["reviewed_at"] and not reviewed["permissions"]["can_edit"]
    revision = {"revision": reviewed["revision"]}
    assert client.patch(url + SUMMARY, params=CASE, json={**revision, **EDIT}).status_code == 409
    assert client.post(url + "/archive", params=CASE, json=revision).status_code == 403
    archived = data(client.post(url + "/archive", params=CASE, headers=DIRECTOR, json=revision))
    assert archived["status"] == "archived" and not archived["permissions"]["can_archive"]
    assert archived["content_json"] == view["content_json"]
    revision = {"revision": archived["revision"]}
    assert client.patch(url + SUMMARY, params=CASE, json={**revision, **EDIT}).status_code == 409
    assert client.post(url + "/review", params=CASE, headers=DIRECTOR, json=revision).status_code == 409
    log = events(pg, url)
    assert [actor for action, actor in log if action == "review"] == [signer]
    assert [actor for action, actor in log if action == "archive"] == ["dept-dir"]
    monkeypatch.delenv("MEDQC_MDT_REVIEW_ENABLED")
    assert client.get(url, params=CASE).status_code == 404
    assert all(
        item["material_id"] != view["material_id"]
        for item in data(client.get(ROOT, params=CASE))["materials"]
    )

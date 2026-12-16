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
    monkeypatch.delenv("MEDQC_MDT_MATERIAL_GRANTS", raising=False)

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

    def submit(*, headers=None, selection=None):
        nonlocal calls
        initial = data(client.get(PATH, params={**CASE, **(selection or {})}, headers=headers))
        request = {**body, "source_content_hash": initial["source_content_hash"]}
        if selection:
            request.update(initial["selected"])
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


def test_discharged_live_versions_are_readable_but_never_reopened(
    generate,
    environment,  # noqa: F811
    monkeypatch,
    pg,  # noqa: F811
):
    client = environment[0]
    monkeypatch.setenv("MEDQC_MDT_EXPORT_ENABLED", "1")
    load = context.load_registration
    monkeypatch.setattr(context, "load_registration", lambda **kw: dict(load(**kw), discharge_datetime=None))
    selection = {"mode": "live", "cutoff_time": "2026-04-03 18:00:00"}
    url = generate(selection=selection)
    original = data(client.get(url, params=CASE))
    signed = data(client.post(url + "/review", params=CASE, json={"revision": original["revision"]}))
    draft_url = generate(selection=selection)
    draft = data(client.get(draft_url, params=CASE))
    monkeypatch.setattr(context, "load_registration", load)
    assert client.get(PATH, params={**CASE, **selection}).status_code == 422
    stale = data(client.get(draft_url, params=CASE))
    assert stale["source_outdated"] and not any(stale["permissions"].values())
    assert stale["content_json"] == draft["content_json"] and stale["cutoff_time"] == draft["cutoff_time"]
    revision = {"revision": draft["revision"]}
    assert client.patch(draft_url + SUMMARY, params=CASE, json={**revision, **EDIT}).status_code == 409
    assert client.post(draft_url + "/review", params=CASE, json=revision).status_code == 409
    assert client.get(draft_url + "/evidence", params={**CASE, "fact_ids": "F001"}).status_code == 409
    current = data(client.get(url, params=CASE))
    assert current["mode"] == "live" and current["source_outdated"] and current["permissions"]["can_export"]
    assert current["content_json"] == signed["content_json"]
    query = {**CASE, "format": "text", "revision": signed["revision"]}
    download = client.get(url + "/export", params=query)
    assert download.status_code == 200 and "合成甲" in download.text and "签署版本" in download.text
    assert "SYN-DISCHARGE-DX" not in download.text
    archived = data(
        client.post(url + "/archive", params=CASE, headers=DIRECTOR, json={"revision": signed["revision"]})
    )
    locked = data(client.get(url, params=CASE))
    assert locked["status"] == "archived" and not any(locked["permissions"].values())
    assert locked["content_json"] == signed["content_json"]
    assert client.get(url + "/export", params={**query, "revision": archived["revision"]}).status_code == 409
    assert events(pg, url).count(("export", "doctor-a")) == 1
    monkeypatch.delenv("MEDQC_MDT_REVIEW_ENABLED")
    preview = data(client.get(draft_url, params=CASE))
    assert preview["source_outdated"] and preview["content_json"] == draft["content_json"]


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
    # 明确数值与方向冲突禁止直接点击确认，必须改写或删除。
    assert patch(multi, "confirm", issue="number_unverified").status_code == 422
    assert patch(multi, "confirm", issue="wording_unverified").status_code == 422
    assert client.post(url + "/review", params=CASE, json={"revision": multi["revision"]}).status_code == 409
    # 无硬矛盾的普通待核（如缺少共同词）允许医生逐项确认。
    soft = data(patch(multi, "edit", text="复核说明。"))
    assert soft["content_json"]["summary"][0]["verification_issues"] == ["citation_unverified"]
    confirmed = data(patch(soft, "confirm", issue="citation_unverified"))
    assert confirmed["stats_json"]["pending_count"] == 0 and not confirmed["blockers"]
    corrected = data(patch(confirmed, "edit", text=EDIT["text"]))
    assert corrected["stats_json"]["pending_count"] == 0 and not corrected["blockers"]
    assert data(client.get(url, params=CASE))["content_json"] == corrected["content_json"]
    log = events(pg, url)
    assert log.count(("edit", "doctor-a")) == 4 and log.count(("confirm", "doctor-a")) == 1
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
                # 异常说明也须带项目名，否则除未阅外还会触发归属不明。
                dict(alert=alert["alert_id"], is_error=True, text="合成检查阴性", reason="待核对", fact_ids=[suspect])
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
    assert client.get(other + "/evidence", params={**CASE, "fact_ids": "F001"}).status_code == 404
    assert client.get(other + "/export", params={**CASE, "format": "text", "revision": 1}).status_code == 404
    assert client.post(other + "/review", params=CASE, json={"revision": 1}).status_code == 404


def _grant(monkeypatch, url, permission):
    grant = dict(
        institute_id=CASE["institute_id"],
        department="内科",
        actor_id="doctor-a",
        material_id=url.rsplit("/", 1)[-1],
        permission=permission,
    )
    monkeypatch.setenv("MEDQC_MDT_MATERIAL_GRANTS", json.dumps([grant]))


def test_material_handoff_and_invitation_are_independent_of_export_and_ownership(
    generate,
    environment,  # noqa: F811
    monkeypatch,
    pg,  # noqa: F811
):
    client = environment[0]
    monkeypatch.setenv("MEDQC_MDT_EXPORT_ENABLED", "1")
    url = generate(headers=DIRECTOR)
    other = generate(headers=DIRECTOR)
    own_ids = {item["material_id"] for item in data(client.get(ROOT, params=CASE))["materials"]}
    _grant(monkeypatch, url, "view")
    assert client.get(url, params=CASE).status_code == 404
    _grant(monkeypatch, url, "review")
    monkeypatch.delenv("MEDQC_MDT_ATTENDING_IDS")
    assert client.get(url, params=CASE).status_code == 404
    monkeypatch.setenv("MEDQC_MDT_ATTENDING_IDS", SIGNERS)
    view = data(client.get(url, params=CASE))
    assert {key for key, enabled in view["permissions"].items() if enabled} == {"can_review", "can_evidence"}
    assert client.get(other, params=CASE).status_code == 404
    assert client.get(other + "/evidence", params={**CASE, "fact_ids": "F001"}).status_code == 404
    assert client.get(other + "/export", params={**CASE, "format": "text", "revision": 1}).status_code == 404
    assert client.post(other + "/review", params=CASE, json={"revision": 1}).status_code == 404
    recent = data(client.get(ROOT, params=CASE))["materials"]
    # 同模块其他用例可能已生成本人草稿。新增加的可见范围仅限本次交接版本。
    assert {item["material_id"] for item in recent} - own_ids == {view["material_id"]}
    handed_off = next(item for item in recent if item["material_id"] == view["material_id"])
    assert client.get(ROOT + "/jobs/" + handed_off["job_id"], params=CASE).status_code == 404
    wrong = {**CASE, "patient_id": "P-colleague", "visit_id": "V-colleague"}
    assert client.get(url, params=wrong).status_code == 403
    refs = {**CASE, "fact_ids": "F001"}
    assert data(client.get(url + "/evidence", params=refs))["items"][0]["available"]
    assert client.get(url + "/replay-comparison", params=CASE).status_code == 403
    revision = {"revision": view["revision"]}
    assert client.patch(url + SUMMARY, params=CASE, json={**revision, **EDIT}).status_code == 403
    signed = data(client.post(url + "/review", params=CASE, json=revision))
    assert signed["status"] == "reviewed" and not signed["permissions"]["can_export"]
    query = {**CASE, "format": "text", "revision": signed["revision"]}
    assert client.get(url + "/export", params=query).status_code == 404
    _grant(monkeypatch, url, "view")
    invited = data(client.get(url, params=CASE))
    assert not any(invited["permissions"].values()) and not invited["rule_details"]
    assert client.get(url + "/evidence", params=refs).status_code == 403
    assert client.get(url + "/export", params=query).status_code == 404
    monkeypatch.setenv("MEDQC_MDT_ROLLOUT", "{}")
    assert client.get(url, params=CASE).status_code == 404
    log = events(pg, url)
    assert log.count(("review", "doctor-a")) == 1 and log.count(("evidence", "doctor-a")) == 1


def test_handoff_revocation_during_source_read_prevents_disclosure_or_signature(
    generate,
    environment,  # noqa: F811
    monkeypatch,
    pg,  # noqa: F811
):
    client = environment[0]
    url = generate(headers=DIRECTOR)
    revision = data(client.get(url, params=CASE, headers=DIRECTOR))["revision"]
    revalidate = context.revalidate

    def revoke(*args, **kwargs):
        ctx = revalidate(*args, **kwargs)
        monkeypatch.delenv("MEDQC_MDT_MATERIAL_GRANTS")
        return ctx

    monkeypatch.setattr(context, "revalidate", revoke)
    _grant(monkeypatch, url, "review")
    assert client.get(url, params=CASE).status_code == 403
    _grant(monkeypatch, url, "review")
    assert client.post(url + "/review", params=CASE, json={"revision": revision}).status_code == 403
    assert not any(actor == "doctor-a" for _, actor in events(pg, url))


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


def test_confirm_section_transaction_conflict_rejection_and_origin_provenance(draft, pg):  # noqa: F811
    client, url, view = draft
    # 1) 在数据库将第 1 节 summary 置为 ai_summary / pending_review，并确认 shadow 模式下 critic_hints 严格为空。
    summary_block = dict(
        view["content_json"]["summary"][0],
        text="病情概述需医生审阅",
        inferred=True,
        provenance="ai_summary",
        origin_provenance="ai_summary",
        review_status="pending_review",
        verification_status="wording_unverified",
        verification_issues=["wording_unverified"],
        verification_notes=["AI 归纳，请医生审阅确认。"],
    )
    with pg.begin() as conn:
        conn.execute(
            text("""
            UPDATE qc.mdt_material
            SET content_json = jsonb_set(content_json, '{summary,0}', CAST(:blk AS jsonb)),
                model_info_json = jsonb_set(
                    coalesce(model_info_json, '{}'::jsonb),
                    '{critic_shadow}',
                    CAST(:shadow AS jsonb)
                )
            WHERE material_id = :id
        """),
            {
                "id": view["material_id"],
                "blk": json.dumps(summary_block, ensure_ascii=False),
                "shadow": json.dumps(
                    {
                        "mode": "shadow",
                        "visible_to_doctor": False,
                        "generated_revision": view["revision"],
                        "stale": False,
                        "assist_hints": [],
                        "items": [{"block_id": "b-summary-1", "verdict": "error", "reason": "内部影子记录"}],
                    },
                    ensure_ascii=False,
                ),
            },
        )
    reloaded = data(client.get(url, params=CASE))
    assert reloaded["critic_hints"] == []
    assert reloaded["section_actions"]["1"]["can_confirm"] is True
    assert reloaded["section_actions"]["1"]["pending_block_ids"] == ["b-summary-1"]

    # 2) 客户端传入不一致的 block_ids -> 409，不推进 revision。
    stale = client.post(
        url + "/sections/confirm",
        params=CASE,
        json={"revision": reloaded["revision"], "section": "1", "block_ids": ["b-wrong"]},
    )
    assert stale.status_code == 409

    # 3) 合法按节确认 -> 200，revision +1，记录脱敏审计事件，保留 origin_provenance=ai_summary。
    confirmed = data(
        client.post(
            url + "/sections/confirm",
            params=CASE,
            json={"revision": reloaded["revision"], "section": "1", "block_ids": ["b-summary-1"]},
        )
    )
    assert confirmed["revision"] == reloaded["revision"] + 1
    blk = confirmed["content_json"]["summary"][0]
    assert blk["review_status"] == "approved"
    assert blk["origin_provenance"] == "ai_summary"
    assert blk["approved_by"] == "doctor-a" and blk["approved_revision"] == confirmed["revision"]
    assert confirmed["section_actions"]["1"]["can_confirm"] is False
    assert ("confirm_section", "doctor-a") in events(pg, url)

    # 4) 漏传 block_ids -> 422；对存在硬冲突（缺失引文 F999）的章节请求按节确认 -> 422 拒绝。
    missing_ids = client.post(
        url + "/sections/confirm",
        params=CASE,
        json={"revision": confirmed["revision"], "section": "2"},
    )
    assert missing_ids.status_code == 422
    bad_block = dict(confirmed["content_json"]["course"][0], fact_ids=["F999"])
    with pg.begin() as conn:
        conn.execute(
            text("""
            UPDATE qc.mdt_material
            SET content_json = jsonb_set(content_json, '{course,0}', CAST(:blk AS jsonb))
            WHERE material_id = :id
        """),
            {"id": view["material_id"], "blk": json.dumps(bad_block, ensure_ascii=False)},
        )
    blocked = client.post(
        url + "/sections/confirm",
        params=CASE,
        json={"revision": confirmed["revision"], "section": "2", "block_ids": ["b-course-1"]},
    )
    assert blocked.status_code == 422

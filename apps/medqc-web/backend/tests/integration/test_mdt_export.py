"""从真实签署事务验证导出门禁、院外文件内容、并发撤权与审计。仅用隔离合成库。"""

import json
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Event
from urllib.parse import unquote
from xml.etree import ElementTree
from zipfile import ZipFile

import fitz
import pytest
from sqlalchemy import text

from app.services import doctor_case_scope
from app.services.mdt_material.repository import request_key
from tests.integration.test_mdt_review import (  # noqa: F401
    CASE,
    DIRECTOR,
    SUMMARY,
    data,
    environment,
    generate,
    panorama_env,
    pg,
    prepared,
    pytestmark,
)

MIME = {
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pdf": "application/pdf",
    "text": "text/plain",
}


@pytest.fixture(autouse=True)
def enable_export(monkeypatch):
    monkeypatch.setenv("MEDQC_MDT_EXPORT_ENABLED", "1")


def sign(client, url, view, headers=None):
    return data(
        client.post(
            url + "/review",
            params=CASE,
            headers=headers,
            json={"revision": view["revision"]},
        )
    )


def download(client, url, view, headers=None, **params):
    query = {**CASE, "format": "text", "revision": view["revision"], **params}
    return client.get(url + "/export", params=query, headers=headers)


@pytest.fixture
def reviewed(generate, environment):  # noqa: F811
    client = environment[0]
    url = generate()
    return client, url, sign(client, url, data(client.get(url, params=CASE)))


def export_events(engine, view):
    with engine.connect() as conn:
        rows = conn.execute(
            text("""
                SELECT event_type, operator, payload_json FROM qc.mdt_material_event
                WHERE material_id=:id AND event_type IN ('export', 'export_failed')
                ORDER BY created_at
            """),
            {"id": view["material_id"]},
        ).all()
    for row in rows:
        payload = row.payload_json
        assert payload["scene"] == view["scene"]
        assert payload["revision"] == view["revision"]
        assert not any(
            s in str(payload) for s in (*CASE.values(), "合成甲", "测试姓名", "SYN-B-ANSWER", "38%")
        )
        if row.event_type == "export_failed":
            assert payload["error_code"]
    return [
        (
            e.event_type,
            e.operator,
            e.payload_json["format"],
            e.payload_json["with_ai_appendix"],
        )
        for e in rows
    ]


def test_only_current_reviewed_revision_can_be_exported(generate, environment, monkeypatch):  # noqa: F811
    client = environment[0]
    url = generate()
    draft = data(client.get(url, params=CASE))
    assert download(client, url, draft).status_code == 409
    assert not draft["permissions"]["can_export"]
    monkeypatch.setenv("MEDQC_MDT_REQUIRE_DIRECTOR_REVIEW", "1")
    pending = sign(client, url, draft)
    assert pending["pending_director"] and not pending["permissions"]["can_export"]
    assert download(client, url, pending, DIRECTOR).status_code == 409
    reviewed = sign(client, url, pending, DIRECTOR)
    assert reviewed["permissions"]["can_export"]
    assert download(client, url, pending).status_code == 409
    assert download(client, url, reviewed).status_code == 200
    archived = data(
        client.post(
            url + "/archive",
            params=CASE,
            headers=DIRECTOR,
            json={"revision": reviewed["revision"]},
        )
    )
    assert archived["status"] == "archived" and not archived["permissions"]["can_export"]
    assert download(client, url, archived, DIRECTOR).status_code == 409


def test_reauthorize_and_reject_forged_parameters_before_export(reviewed, generate, pg, monkeypatch):  # noqa: F811
    client, url, view = reviewed
    assert download(*reviewed, institute_id="H-B").status_code == 403
    assert download(*reviewed, DIRECTOR, patient_id="P-otherdept", visit_id="V-otherdept").status_code == 403
    # 主任同时有权看两份病历，旧链接仍不能跨病例读取。
    assert download(*reviewed, DIRECTOR, patient_id="P-colleague", visit_id="V-colleague").status_code == 404
    for role in ("admin-u", "dept-qc"):
        assert download(*reviewed, {"Authorization": f"Bearer {role}"}).status_code == 403
    other = generate(headers=DIRECTOR)
    director_view = sign(client, other, data(client.get(other, params=CASE, headers=DIRECTOR)), DIRECTOR)
    assert download(client, other, director_view).status_code == 404
    for invalid in (
        {"scene": "external"},
        {"reviewed_by": "dept-dir"},
        {"format": "html"},
        {"format": ["docx", "text"]},
        {"revision": "true"},
        {"with_ai_appendix": "invalid"},
    ):
        assert download(*reviewed, **invalid).status_code == 422
    assert client.get(url + "/export", params={**CASE, "format": "text"}).status_code == 422
    monkeypatch.setenv("MEDQC_MDT_EXPORT_ENABLED", "0")
    assert not data(client.get(url, params=CASE))["permissions"]["can_export"]
    assert download(*reviewed).status_code == 404
    monkeypatch.setenv("MEDQC_MDT_EXPORT_ENABLED", "1")
    monkeypatch.setenv("MEDQC_MDT_REVIEW_ENABLED", "0")
    assert download(*reviewed).status_code == 404
    assert not export_events(pg, view) and not export_events(pg, director_view)


def unpack(response, kind):
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].split(";")[0] == MIME[kind]
    assert "no-store" in response.headers["cache-control"]
    metadata = unquote(response.headers.get("content-disposition", ""))
    if kind == "docx":
        with ZipFile(BytesIO(response.content)) as package:
            parts = {k: package.read(k) for k in package.namelist() if k.endswith((".xml", ".rels"))}
        body = "".join(
            "".join(ElementTree.fromstring(xml).itertext())
            for key, xml in parts.items()
            if key.startswith(("word/document.", "word/header", "word/footer"))
        )
        metadata += "".join(xml.decode("utf-8") for xml in parts.values())
    elif kind == "pdf":
        with fitz.open(stream=response.content, filetype="pdf") as document:
            body = "".join(page.get_text() for page in document)
            metadata += str(document.metadata) + document.get_xml_metadata()
    else:
        body = response.content.decode("utf-8")
    return "".join(body.split()), "".join(metadata.split())


def edit(client, url, view, path, value):
    payload = {"revision": view["revision"], "action": "edit", "text": value}
    return data(client.patch(url + path, params=CASE, json=payload))


def test_external_files_only_contain_signed_redacted_content(generate, environment, monkeypatch, pg):  # noqa: F811
    client, request, model, report, _ = environment
    request["scene"] = "external"
    report["conclusion"] += "。记录涉及华法林和黑便。"
    respond = model.generate

    async def with_hints(prompt, **options):
        response = await respond(prompt, **options)
        details = json.loads(prompt)
        if details["stage"] == "draft":
            (rule,) = details["nominations"]["rules"]
            message = response["choices"][0]["message"]
            payload = json.loads(message["content"])
            payload["extra_hints"] = [{"text": "合成甲待核实", "fact_ids": ["F001"]}]
            payload["rule_hints"] = [
                dict(
                    rule=rule["rule_id"],
                    applicable=True,
                    text="华法林与黑便",
                    reason="时序待核",
                    fact_ids=["X01"],
                )
            ]
            message["content"] = json.dumps(payload)
        return response

    monkeypatch.setattr(model, "generate", with_hints)
    url = generate()
    draft = data(client.get(url, params=CASE))
    updated = edit(
        client,
        url,
        draft,
        SUMMARY,
        "2026-04-01，患者姓名：测试姓名，主管医生：合成主治甲，合成甲手改记录。",
    )
    (hint,) = updated["content_json"]["extra_hints"]
    updated = edit(
        client,
        url,
        updated,
        "/blocks/" + hint["block_id"],
        "合成甲额外线索，患者姓名：测试姓名。",
    )
    assert "测试姓名" in updated["content_json"]["extra_hints"][0]["text"]
    # rule_hints 的自由概括属于 AI 归纳待审阅，通过显式提交 block_ids 按节确认 7a 闭环后再签署。
    sec_7a = updated.get("section_actions", {}).get("7a", {})
    if sec_7a.get("can_confirm"):
        updated = data(
            client.post(
                url + "/sections/confirm",
                params=CASE,
                json={
                    "revision": updated["revision"],
                    "section": "7a",
                    "block_ids": sec_7a["pending_block_ids"],
                },
            )
        )
    reviewed = sign(client, url, updated)
    assert reviewed["scene"] == "external" and reviewed["permissions"]["can_export"]
    declaration = "".join(reviewed["review_declaration"].split())
    assert declaration.startswith("AI辅助生成，以原始病历为准，已由") and declaration.endswith("审核。")
    assert download(client, url, reviewed, scene="internal").status_code == 422
    forbidden = (
        *CASE.values(),
        "测试姓名",
        "合成主治甲",
        "合成科主任",
        "doctor-a",
        "dept-dir",
        "2026-04",
        "2026年4月",
        "2026040",
        "SYN-B-ANSWER",
        "SYN-DISCHARGE-DX",
        "SYN-LATEST-QC",
        "F001",
        "X01",
        "b-summary-1",
    )
    expected = []
    for kind in MIME:
        for appendix in (False, True):
            options = {"with_ai_appendix": True} if appendix else {}
            response = download(client, url, reviewed, DIRECTOR, format=kind, **options)
            body, metadata = unpack(response, kind)
            assert not [s for s in forbidden if s in body or s in metadata]
            for marker in (
                declaration,
                "机密·仅限本次会诊讨论",
                "院外",
                "回放",
                "入院第1天",
                "入院第3天",
                "入院第4天",
                "合成甲手改记录",
                "LVEF38%",
                "还需核实什么",
            ):
                assert marker in body
            for marker in ("附录·AI提示与用药风险", "额外线索", "时序待核"):
                assert (marker in body) is appendix
            expected.append(("export", "dept-dir", kind, appendix))
    assert export_events(pg, reviewed) == expected
    assert data(client.get(url, params=CASE))["content_json"] == updated["content_json"]


def test_render_failure_is_audited_without_content_and_allows_retry(reviewed, pg, monkeypatch):  # noqa: F811
    from app.services.mdt_material import export

    def fail(*args, **kwargs):
        raise RuntimeError("合成甲 测试姓名 SYN-B-ANSWER")

    with monkeypatch.context() as patch:
        patch.setattr(export, "render_export", fail)
        response = download(*reviewed, format="pdf", with_ai_appendix=True)
    assert response.status_code == 503 and "content-disposition" not in response.headers
    assert not any(s in response.text for s in ("合成甲", "测试姓名", "SYN-B-ANSWER"))
    client, url, view = reviewed
    current = data(client.get(url, params=CASE))
    assert current["status"] == "reviewed" and current["revision"] == view["revision"]
    body, _ = unpack(download(*reviewed, with_ai_appendix=False), "text")
    assert "2026-04-04" in body and "SYN-B-ANSWER" not in body
    assert export_events(pg, view) == [
        ("export_failed", "doctor-a", "pdf", True),
        ("export", "doctor-a", "text", False),
    ]


@pytest.mark.parametrize("change, status", [("archive", 409), ("revoke", 403)])
def test_recheck_after_render_before_releasing_bytes(reviewed, pg, monkeypatch, change, status):  # noqa: F811
    from app.services.mdt_material import export

    client, url, view = reviewed
    rendering, resume = Event(), Event()

    def render(*args, **kwargs):
        rendering.set()
        assert resume.wait(timeout=10)
        return b"STALE-FILE"

    monkeypatch.setattr(export, "render_export", render)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(download, *reviewed)
        try:
            assert rendering.wait(timeout=10)
            if change == "archive":
                archived = client.post(
                    url + "/archive",
                    params=CASE,
                    headers=DIRECTOR,
                    json={"revision": view["revision"]},
                )
                assert data(archived)["status"] == "archived"
            else:
                # 此夹具将账号与病例授权表绑定在独立的内存 SQLite。
                with doctor_case_scope.SessionLocal() as session:
                    actor = session.get(doctor_case_scope.SysUser, "doctor-a")
                    actor.role = "admin"
                    actor.roles_json = json.dumps(["admin"])
                    session.commit()
        finally:
            resume.set()
        response = pending.result(timeout=10)
    assert response.status_code == status
    assert b"STALE-FILE" not in response.content and "content-disposition" not in response.headers
    assert export_events(pg, view) == [("export_failed", "doctor-a", "text", False)]


@pytest.mark.parametrize("tampered", ["content", "scene", "cutoff", "mode"])
def test_modified_signed_copy_is_never_exported(generate, environment, pg, tampered):  # noqa: F811
    client, request, *_ = environment
    request["scene"] = "remote"
    url = generate()
    view = sign(client, url, data(client.get(url, params=CASE)))
    params = {"id": view["material_id"]}
    with pg.begin() as conn:
        if tampered == "content":
            sql = """UPDATE qc.mdt_material SET content_json=jsonb_set(content_json,'{title,text}','"合成篡改"')
                     WHERE material_id=:id"""
        elif tampered == "cutoff":
            sql = (
                "UPDATE qc.mdt_material SET cutoff_time=cutoff_time + interval '1 day' WHERE material_id=:id"
            )
        elif tampered == "mode":
            sql = "UPDATE qc.mdt_material SET mode='live' WHERE material_id=:id"
        else:
            # 一并更改请求去重键，保证导出仍要核验签署审计所绑定的旧场景。
            author, source, binding, original = conn.execute(
                text("""SELECT created_by, source_id, source_binding, inputs_json
                        FROM qc.mdt_material WHERE material_id=:id"""),
                params,
            ).one()
            params["dedup_key"] = request_key(author, source, binding, dict(original, scene="internal"))
            sql = """UPDATE qc.mdt_material SET inputs_json=jsonb_set(inputs_json,'{scene}','"internal"'),
                     dedup_key=:dedup_key
                     WHERE material_id=:id"""
        conn.execute(text(sql), params)
    response = download(client, url, view)
    assert response.status_code == 409 and "合成篡改" not in response.text


def test_legacy_draft_is_directly_signable_without_mutating_blocks_and_signed_export_checks_hash(
    generate, environment, pg
):  # noqa: F811
    """MDT-SIMPLIFY-03：取消红黄灯与指令词阻断后，含历史待审标记的草稿允许整篇签署，且绝不自动写入 approved。"""
    client = environment[0]
    url = generate()
    view = data(client.get(url, params=CASE))
    legacy_block = dict(
        view["content_json"]["summary"][0],
        review_status="pending_review",
        verification_issues=["wording_unverified"],
    )
    with pg.begin() as conn:
        conn.execute(
            text("""UPDATE qc.mdt_material
                    SET content_json=jsonb_set(content_json, '{summary,0}', CAST(:blk AS jsonb))
                    WHERE material_id=:id"""),
            {"id": view["material_id"], "blk": json.dumps(legacy_block, ensure_ascii=False)},
        )
    old = data(client.get(url, params=CASE))
    assert old["permissions"]["can_review"] and not old["blockers"]
    signed = data(client.post(url + "/review", params=CASE, json={"revision": old["revision"]}))
    assert signed["status"] == "reviewed"
    # 历史句块保持原状，绝不伪造 review_status="approved"
    assert signed["content_json"]["summary"][0].get("review_status") == "pending_review"
    assert download(client, url, signed).status_code == 200


def test_legacy_signature_can_be_read_but_not_exported(reviewed, pg):  # noqa: F811
    client, url, view = reviewed
    with pg.begin() as conn:
        conn.execute(
            text("""UPDATE qc.mdt_material_event SET payload_json=payload_json - 'input_hash' - 'scene'
                    WHERE material_id=:id AND event_type='review'"""),
            {"id": view["material_id"]},
        )
    old = data(client.get(url, params=CASE))
    assert old["status"] == "reviewed" and not old["permissions"]["can_export"]
    assert download(*reviewed).status_code == 409


def test_failed_success_audit_withholds_the_file(reviewed, pg, monkeypatch):  # noqa: F811
    from app.services.mdt_material import export_service

    original = export_service.audit

    def fail_success(session, material_id, operator, event_type, **payload):
        original(session, material_id, operator, event_type, **payload)
        if event_type == "export":
            raise RuntimeError("合成内部审计错误")

    monkeypatch.setattr(export_service, "audit", fail_success)
    response = download(*reviewed)
    assert response.status_code == 503 and "content-disposition" not in response.headers
    assert "合成内部审计错误" not in response.text and "仅限本次会诊讨论" not in response.text
    assert export_events(pg, reviewed[2]) == [("export_failed", "doctor-a", "text", False)]


def test_changed_source_warns_without_replacing_reviewed_snapshot(reviewed, environment, monkeypatch):  # noqa: F811
    from app.services.mdt_material import context

    # 1) R3 正对照：未引用且未在表格展示的无关文书变动，导出时仅提示“资料已修订”且不替换已签快照。
    orig_load = context.load_current_documents

    def docs_with_unrelated_revision(**kwargs):
        docs = orig_load(**kwargs)["documents"]
        return {
            "documents": [
                dict(doc, content="无关常规记录已补充。") if doc["document_id"] == "d2" else doc
                for doc in docs
            ]
        }

    monkeypatch.setattr(context, "load_current_documents", docs_with_unrelated_revision)
    body, _ = unpack(download(*reviewed), "text")
    assert "资料已修订" in body and "LVEF38%" in body
    assert "无关常规记录已补充" not in body

    # 2) R3 反例：直接篡改已展示检查表行 X01 的结论 -> 触发证据失效并阻断导出（422）。
    orig_conc = environment[3]["conclusion"]
    try:
        environment[3]["conclusion"] = "合成修订结论"
        assert download(*reviewed).status_code == 422
    finally:
        environment[3]["conclusion"] = orig_conc


def test_e3_timestamp_mutation_e4_missing_ref_and_e5_table_directive_block_export(
    reviewed, environment, pg
):  # noqa: F811
    client, url, view = reviewed
    # E3：已签稿摘要引用 X01，当前检查报告同 record_id、同结论但 report_time 变更 -> 阻断导出（409）。
    orig_time = environment[3]["report_time"]
    orig_avail = environment[3]["available_at"]
    with pg.begin() as conn:
        orig_content = conn.execute(
            text("SELECT content_json FROM qc.mdt_material WHERE material_id=:id"),
            {"id": view["material_id"]},
        ).scalar_one()
        conn.execute(
            text("""
            UPDATE qc.mdt_material
            SET content_json = jsonb_set(
                jsonb_set(content_json, '{summary,0,text}', '"心脏超声：LVEF 38%"'::jsonb),
                '{summary,0,fact_ids}',
                '["X01"]'::jsonb
            )
            WHERE material_id = :id
        """),
            {"id": view["material_id"]},
        )
    try:
        shifted = orig_time.replace(hour=orig_time.hour + 1)
        environment[3]["report_time"] = shifted
        environment[3]["available_at"] = shifted
        assert download(client, url, view).status_code == 409
    finally:
        environment[3]["report_time"] = orig_time
        environment[3]["available_at"] = orig_avail
        with pg.begin() as conn:
            conn.execute(
                text("UPDATE qc.mdt_material SET content_json = CAST(:c AS jsonb) WHERE material_id=:id"),
                {"id": view["material_id"], "c": json.dumps(orig_content, ensure_ascii=False)},
            )

    # E5：表格列（exams.conclusion）注入治疗指令 -> 阻断导出（409）。
    with pg.begin() as conn:
        conn.execute(
            text("""
            UPDATE qc.mdt_material
            SET content_json = jsonb_set(content_json, '{exams,0,conclusion}', '"建议立即停用甲药"'::jsonb)
            WHERE material_id = :id
        """),
            {"id": view["material_id"]},
        )
    try:
        assert download(client, url, view).status_code == 409
    finally:
        with pg.begin() as conn:
            conn.execute(
                text("UPDATE qc.mdt_material SET content_json = CAST(:c AS jsonb) WHERE material_id=:id"),
                {"id": view["material_id"], "c": json.dumps(orig_content, ensure_ascii=False)},
            )

    # E4：已签稿声明了 evidence_json 中不存在的 fact_id -> 阻断导出（409）。
    with pg.begin() as conn:
        conn.execute(
            text("""
            UPDATE qc.mdt_material
            SET content_json = jsonb_set(content_json, '{title,fact_ids}', '["F999"]'::jsonb)
            WHERE material_id = :id
        """),
            {"id": view["material_id"]},
        )
    assert download(client, url, view).status_code == 409

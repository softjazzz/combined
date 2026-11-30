from __future__ import annotations

import io
import json
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from app.core.security import get_current_user
from app.database import connection as db_connection
from app.database.models.v36_reports import SysUser
from app.routers import qc_reference_catalogs as catalog_router
from app.routers import qc_sichuan as qc_sichuan_router
from app.services import qc_reference_catalog_service as svc
from app.services.luxian_0609.continuity_result_mapping import (
    validate_published_continuity_facts,
)
from app.services.luxian_0609.extended_document.antimicrobial_action_extraction import (
    antimicrobial_names_in,
    special_antimicrobial_mentioned_in_text,
    special_antimicrobial_names_in,
)
from app.services.luxian_0609.extended_document.invasive_procedure_record import (
    invasive_procedure_names,
    load_invasive_procedure_catalog,
)
from app.services.luxian_0609.key_antimicrobial_catalog import (
    KEY_ANTIMICROBIALS,
    key_antimicrobials_in_order,
    safe_specimen_display_facts,
)
from app.services.luxian_0609.surgery_procedure_catalog import (
    classify_surgery_procedure,
    load_surgery_procedure_catalog,
)


def _create_isolated_db():
    engine = sa.create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=sa.pool.StaticPool,
    )
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                """
                CREATE TABLE sync_config_registry (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    namespace TEXT NOT NULL,
                    config_key TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    version INTEGER DEFAULT 1,
                    updated_by TEXT,
                    source TEXT,
                    change_reason TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(namespace, config_key)
                )
                """
            )
        )
    SysUser.__table__.create(engine, checkfirst=True)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine, factory


def _seed_user(
    factory,
    *,
    user_id: str,
    role: str,
    roles_json: str | None = None,
    institute_id: str | None = None,
    full_name: str = "",
    email: str = "",
    is_active: bool = True,
) -> None:
    with factory() as session:
        session.add(
            SysUser(
                id=user_id,
                username=user_id,
                email=email or f"{user_id}@hospital.local",
                password_hash="not-used",
                display_name=full_name or user_id,
                role=role,
                roles_json=roles_json,
                department="",
                institute_id=institute_id,
                is_active=is_active,
            )
        )
        session.commit()


# ---------------------------------------------------------------------------
# 1. Service CRUD, 乐观锁, 名称唯一性, CSV 导入与恢复默认
# ---------------------------------------------------------------------------


def test_service_crud_optimistic_lock_and_reset():
    _engine, factory = _create_isolated_db()
    inst = "HOSP-A"

    # 新增自定义特殊抗菌药（带别名和排除词）
    res1 = svc.upsert_catalog_item(
        inst,
        svc.CATALOG_KEY_SPECIAL_ANTIMICROBIAL,
        {
            "name": "头孢他啶阿维巴坦",
            "aliases": ["思福妥", "头孢他啶/阿维巴坦"],
            "exclude_terms": ["外用"],
            "note": "本院 2026 年药事会新增",
        },
        actor_id="u1",
        actor_name="管理员",
        expected_revision=0,
        session_factory=factory,
    )
    assert res1["revision"] == 1
    assert res1["override_status"] == "custom"

    # 乐观锁冲突：传入过期 expected_revision=0 -> 409
    with pytest.raises(svc.CatalogConflictError) as conflict_exc:
        svc.upsert_catalog_item(
            inst,
            svc.CATALOG_KEY_SPECIAL_ANTIMICROBIAL,
            {"name": "氨曲南阿维巴坦"},
            actor_id="u1",
            expected_revision=0,
            session_factory=factory,
        )
    assert conflict_exc.value.status_code == 409
    assert conflict_exc.value.details["current_revision"] == 1

    # 停用基线药物 + 还原默认 + 删除自定义
    res2 = svc.update_catalog_item_status(
        inst,
        svc.CATALOG_KEY_SPECIAL_ANTIMICROBIAL,
        "美罗培南",
        "disable",
        actor_id="u1",
        expected_revision=1,
        session_factory=factory,
    )
    assert res2["revision"] == 2
    assert res2["override_status"] == "disabled"

    page = svc.query_catalog_items(
        inst,
        svc.CATALOG_KEY_SPECIAL_ANTIMICROBIAL,
        source_filter="modified",
        session_factory=factory,
    )
    statuses = {item["name"]: item["override_status"] for item in page["items"]}
    assert statuses["头孢他啶阿维巴坦"] == "custom"
    assert statuses["美罗培南"] == "disabled"

    # 恢复默认基线
    res3 = svc.reset_catalog_to_baseline(
        inst,
        svc.CATALOG_KEY_SPECIAL_ANTIMICROBIAL,
        actor_id="u1",
        expected_revision=2,
        session_factory=factory,
    )
    assert res3["revision"] == 3
    assert res3["cleared_overrides"] == 2

    after_reset = svc.query_catalog_items(
        inst,
        svc.CATALOG_KEY_SPECIAL_ANTIMICROBIAL,
        source_filter="modified",
        session_factory=factory,
    )
    assert after_reset["total"] == 0


def test_surgery_catalog_rejects_duplicate_active_name_across_codes():
    _engine, factory = _create_isolated_db()
    inst = "HOSP-A"
    baseline_items = load_surgery_procedure_catalog()
    sample = baseline_items[0]

    with pytest.raises(svc.CatalogValidationError) as exc_info:
        svc.upsert_catalog_item(
            inst,
            svc.CATALOG_KEY_SURGERY,
            {
                "code": "HOSP-DUP-01",
                "name": sample.name,
                "category": "手术",
                "effective_level": "四级",
            },
            actor_id="u1",
            session_factory=factory,
        )
    assert exc_info.value.status_code == 422
    assert sample.code in exc_info.value.message


def test_csv_import_utf8_gbk_merge_replace_and_atomic_rollback():
    _engine, factory = _create_isolated_db()
    inst = "HOSP-CSV"

    # 1. 所有 4 份目录均可生成 UTF-8 BOM 模板
    for key in svc.CATALOG_KEYS:
        filename, content = svc.build_catalog_csv_template(key)
        assert filename.endswith(".csv")
        assert content.startswith(b"\xef\xbb\xbf")

    # 2. GBK 编码导入重点抗菌药物（merge）
    gbk_csv = (
        "通用名,药物分类,别名,排除词,状态,备注\n"
        "本院特控药甲,碳青霉烯类,特控甲针|TKJ,滴眼液,active,GBK导入测试\n"
    ).encode("gb18030")
    r1 = svc.import_catalog_csv(
        inst,
        svc.CATALOG_KEY_KEY_ANTIMICROBIAL,
        gbk_csv,
        mode="merge",
        actor_id="u1",
        expected_revision=0,
        session_factory=factory,
    )
    assert r1["revision"] == 1
    assert r1["added"] == 1

    # 3. 含非法行的 CSV 应整批回滚（原子性）
    bad_csv = (
        "通用名,药物分类,别名,排除词,状态,备注\n"
        "本院特控药乙,糖肽类,,,active,合法行\n"
        "不存在的基线药,糖肽类,,,disabled,非法停用非基线\n"
    ).encode("utf-8-sig")
    with pytest.raises(svc.CatalogValidationError) as bad_exc:
        svc.import_catalog_csv(
            inst,
            svc.CATALOG_KEY_KEY_ANTIMICROBIAL,
            bad_csv,
            mode="merge",
            actor_id="u1",
            expected_revision=1,
            session_factory=factory,
        )
    assert bad_exc.value.status_code == 422
    assert bad_exc.value.details["errors"][0]["row"] == 3
    # 确认合法行也未被写入
    after_fail = svc.query_catalog_items(
        inst,
        svc.CATALOG_KEY_KEY_ANTIMICROBIAL,
        keyword="本院特控药乙",
        session_factory=factory,
    )
    assert after_fail["total"] == 0

    # 4. replace_overrides 清空旧覆盖并重建（含 disabled 基线项）
    replace_csv = (
        "通用名,药物分类,别名,排除词,状态,备注\n"
        "本院特控药丙,多黏菌素类,特控丙,,active,全量替换\n"
        "美罗培南,碳青霉烯类,,,disabled,本院暂不纳入\n"
    ).encode("utf-8-sig")
    r2 = svc.import_catalog_csv(
        inst,
        svc.CATALOG_KEY_KEY_ANTIMICROBIAL,
        replace_csv,
        mode="replace_overrides",
        actor_id="u1",
        expected_revision=1,
        session_factory=factory,
    )
    assert r2["revision"] == 2
    assert r2["added"] == 1
    assert r2["disabled"] == 1
    modified = svc.query_catalog_items(
        inst,
        svc.CATALOG_KEY_KEY_ANTIMICROBIAL,
        source_filter="modified",
        session_factory=factory,
    )
    mod_map = {item["name"]: item["override_status"] for item in modified["items"]}
    assert "本院特控药甲" not in mod_map
    assert mod_map == {"本院特控药丙": "custom", "美罗培南": "disabled"}


# ---------------------------------------------------------------------------
# 2. 4 份 LX0609 规则引擎集成与任务级冻结隔离验证
# ---------------------------------------------------------------------------


def test_engine_hooks_all_four_catalogs_and_frozen_snapshot_readback():
    _engine, factory = _create_isolated_db()
    inst = "HOSP-ENG"

    # (1) 手术分级目录：升级普通手术为四级、覆写皮肤缝合排除项 86.59、停用内置四级手术
    baseline_surgery = load_surgery_procedure_catalog()
    level4_sample = next(
        item for item in baseline_surgery if item.category == "手术" and item.effective_level == "四级"
    )
    level1_sample = next(
        item for item in baseline_surgery if item.category == "手术" and item.effective_level == "一级"
    )
    svc.upsert_catalog_item(
        inst,
        svc.CATALOG_KEY_SURGERY,
        {
            "code": level1_sample.code,
            "name": level1_sample.name,
            "category": "手术",
            "effective_level": "四级",
        },
        actor_id="u1",
        session_factory=factory,
    )
    svc.upsert_catalog_item(
        inst,
        svc.CATALOG_KEY_SURGERY,
        {
            "code": "86.5900",
            "name": "复杂皮肤缝合重建术",
            "category": "手术",
            "effective_level": "二级",
        },
        actor_id="u1",
        session_factory=factory,
    )
    svc.update_catalog_item_status(
        inst,
        svc.CATALOG_KEY_SURGERY,
        level4_sample.code,
        "disable",
        actor_id="u1",
        session_factory=factory,
    )

    # (2) 特殊使用级抗菌药物：新增本院特控药（含别名+排除词）+ 停用基线美罗培南
    svc.upsert_catalog_item(
        inst,
        svc.CATALOG_KEY_SPECIAL_ANTIMICROBIAL,
        {
            "name": "依拉环素",
            "aliases": ["依拉环素针", "Xerava"],
            "exclude_terms": ["皮试", "外用"],
        },
        actor_id="u1",
        session_factory=factory,
    )
    svc.update_catalog_item_status(
        inst,
        svc.CATALOG_KEY_SPECIAL_ANTIMICROBIAL,
        "美罗培南",
        "disable",
        actor_id="u1",
        session_factory=factory,
    )

    # (3) 重点抗菌药物：新增 2 个本院重点药 + 停用 1 个基线亚胺培南（总计 baseline + 1）
    svc.upsert_catalog_item(
        inst,
        svc.CATALOG_KEY_KEY_ANTIMICROBIAL,
        {
            "name": "院内测试重点药甲",
            "category": "噁唑烷酮类",
            "aliases": ["优喜泰测试"],
            "exclude_terms": ["外用"],
        },
        actor_id="u1",
        session_factory=factory,
    )
    svc.upsert_catalog_item(
        inst,
        svc.CATALOG_KEY_KEY_ANTIMICROBIAL,
        {
            "name": "院内测试重点药乙",
            "category": "截短侧耳素类",
        },
        actor_id="u1",
        session_factory=factory,
    )
    svc.update_catalog_item_status(
        inst,
        svc.CATALOG_KEY_KEY_ANTIMICROBIAL,
        "亚胺培南",
        "disable",
        actor_id="u1",
        session_factory=factory,
    )

    # (4) 有创操作目录：新增自定义有创操作 + 停用一条内置基线有创操作
    baseline_invasive = load_invasive_procedure_catalog()
    disabled_invasive_item = baseline_invasive[0]
    svc.upsert_catalog_item(
        inst,
        svc.CATALOG_KEY_INVASIVE,
        {"code": "P99", "name": "经皮肝穿刺胆道引流术"},
        actor_id="u1",
        session_factory=factory,
    )
    svc.update_catalog_item_status(
        inst,
        svc.CATALOG_KEY_INVASIVE,
        disabled_invasive_item.code,
        "disable",
        actor_id="u1",
        session_factory=factory,
    )

    # 冻结任务级快照（模拟创建批量质控任务）
    frozen_snapshot = svc.capture_catalog_snapshots_for_institutes([inst], session_factory=factory)
    task_filters = {svc.LX0609_REFERENCE_CATALOGS_FILTER_KEY: frozen_snapshot}

    # 在冻结快照上下文中验证 4 份目录引擎生效
    with svc.activate_task_reference_catalogs(task_filters, inst):
        # 1) 手术分级
        upgraded = classify_surgery_procedure(code=level1_sample.code, name=level1_sample.name)
        assert upgraded is not None and upgraded.effective_level == "四级" and upgraded.is_surgery

        suture_override = classify_surgery_procedure(code="86.5900", name="复杂皮肤缝合重建术")
        assert suture_override is not None
        assert suture_override.is_surgery is True
        assert suture_override.effective_level == "二级"

        disabled_surg = classify_surgery_procedure(code=level4_sample.code, name=level4_sample.name)
        assert disabled_surg is not None
        assert disabled_surg.source == "hospital_disabled"
        assert disabled_surg.is_surgery is False
        assert disabled_surg.effective_level == ""

        # 2) 特殊使用级抗菌药物
        assert special_antimicrobial_names_in({"generic_name": "注射用依拉环素针 50mg"}) == ("依拉环素",)
        assert special_antimicrobial_names_in({"generic_name": "依拉环素皮试液"}) == ()
        assert special_antimicrobial_mentioned_in_text("依拉环素", "经感染科会诊同意启用Xerava抗感染") is True
        assert special_antimicrobial_mentioned_in_text("依拉环素", "仅外用依拉环素软膏") is False
        # 停用美罗培南：05-01-06 不再按特殊级触发，但 05-01-02/03/05 通用抗菌药识别不受影响！
        assert special_antimicrobial_names_in({"generic_name": "注射用美罗培南 1g"}) == ()
        assert "美罗培南" in antimicrobial_names_in({"generic_name": "注射用美罗培南 1g"})
        assert "依拉环素" in antimicrobial_names_in({"generic_name": "注射用依拉环素针 50mg"})

        # 3) 重点抗菌药物
        assert key_antimicrobials_in_order({"brand_name": "优喜泰测试 400mg"}) == ("院内测试重点药甲",)
        assert key_antimicrobials_in_order({"generic_name": "院内测试重点药甲外用凝胶"}) == ()
        assert key_antimicrobials_in_order({"generic_name": "注射用亚胺培南西司他丁钠"}) == ()
        # 验证动态上限（baseline + 1 在覆盖上下文中合法）
        expanded_count = len(KEY_ANTIMICROBIALS) + 1
        facts_ok = safe_specimen_display_facts(
            {
                "verification_kind": "key_antimicrobial_specimen_check",
                "key_drug_count": expanded_count,
                "specimen_before_first_order": False,
            }
        )
        assert facts_ok is not None and facts_ok["key_drug_count"] == expanded_count

        # 4) 有创操作目录
        names = invasive_procedure_names()
        assert "经皮肝穿刺胆道引流术" in names
        assert disabled_invasive_item.name not in names

    # 退出上下文后默认基线完好无损
    assert "美罗培南" in special_antimicrobial_names_in({"generic_name": "注射用美罗培南 1g"})
    assert disabled_invasive_item.name in invasive_procedure_names()
    assert "经皮肝穿刺胆道引流术" not in invasive_procedure_names()

    # 将在线目录全部恢复默认，模拟“后续改目录后回读历史任务结果”
    for key in svc.CATALOG_KEYS:
        svc.reset_catalog_to_baseline(inst, key, actor_id="u1", session_factory=factory)

    # 历史结果中的自定义有创操作，在原任务冻结快照上下文下仍可合法通过合同校验！
    hist_facts = {
        "failure_kind": "invasive_procedure_record_missing",
        "procedures": ["经皮肝穿刺胆道引流术"],
        "procedure_count": 1,
        "missing_procedures": ["经皮肝穿刺胆道引流术"],
    }
    valid_without_snapshot, _ = validate_published_continuity_facts(
        rule_id="LX0609-10-03-01",
        raw=hist_facts,
        status="non_compliant",
    )
    assert valid_without_snapshot is False

    with svc.activate_task_reference_catalogs(task_filters, inst):
        valid_with_snapshot, _ = validate_published_continuity_facts(
            rule_id="LX0609-10-03-01",
            raw=hist_facts,
            status="non_compliant",
        )
    assert valid_with_snapshot is True


# ---------------------------------------------------------------------------
# 3. REST API 与持久化账号 RBAC 矩阵（零 Mock 鉴权，真实 SQLite）
# ---------------------------------------------------------------------------


def _build_api_test_client(monkeypatch):
    _engine, factory = _create_isolated_db()
    monkeypatch.setattr(db_connection, "SessionLocal", factory)
    monkeypatch.setattr(db_connection, "engine", _engine)

    _seed_user(factory, user_id="u_sync", role="sync_admin", institute_id=None, full_name="同步管理员")
    _seed_user(factory, user_id="u_global_admin", role="admin", institute_id="", full_name="全局管理员")
    _seed_user(factory, user_id="u_bound_admin", role="admin", institute_id="HOSP-A", full_name="A院管理员")
    _seed_user(factory, user_id="u_qc_mgr", role="qc_manager", institute_id="HOSP-A", full_name="A院质控主管")
    _seed_user(factory, user_id="u_qc_staff", role="qc_staff", institute_id="HOSP-A", full_name="A院质控员")
    _seed_user(factory, user_id="u_dept_qc", role="dept_qc", institute_id="HOSP-A", full_name="科室质控员")
    _seed_user(factory, user_id="u_dept_dir", role="dept_director", institute_id="HOSP-A", full_name="科室主任")
    _seed_user(factory, user_id="u_doctor", role="doctor", institute_id="HOSP-A", full_name="临床医生")
    _seed_user(
        factory,
        user_id="u_demo",
        role="admin",
        institute_id="HOSP-A",
        email="demo@medqc.local",
        full_name="功能演示账号",
    )

    active_principal: dict[str, Any] = {"user_id": "u_bound_admin", "roles": ["admin"]}

    app = FastAPI()
    app.include_router(catalog_router.router)
    app.include_router(qc_sichuan_router.router)
    app.dependency_overrides[get_current_user] = lambda: dict(active_principal)
    client = TestClient(app)
    return client, active_principal, factory


def test_api_rbac_matrix_and_full_http_lifecycle(monkeypatch):
    client, principal, _factory = _build_api_test_client(monkeypatch)

    # 1. 绑定院区的 qc_manager 可读写本院，跨院区 403
    principal.update({"user_id": "u_qc_mgr", "roles": ["qc_manager"]})
    r_list = client.get("/api/v1/qc/reference-catalogs")
    assert r_list.status_code == 200
    payload = r_list.json()["data"]
    assert payload["institute_id"] == "HOSP-A"
    assert payload["can_edit"] is True
    assert len(payload["catalogs"]) == 4

    # 跨院区读取 -> 403
    assert client.get("/api/v1/qc/reference-catalogs?institute_id=HOSP-B").status_code == 403
    # 跨院区写入 -> 403
    assert (
        client.put(
            "/api/v1/qc/reference-catalogs/special_antimicrobial/items",
            json={"institute_id": "HOSP-B", "name": "本院测试药"},
        ).status_code
        == 403
    )

    # 本院写入 -> 200
    r_put = client.put(
        "/api/v1/qc/reference-catalogs/special_antimicrobial/items",
        json={
            "name": "依拉环素",
            "aliases": ["依拉环素针"],
            "exclude_terms": ["外用"],
            "expected_revision": 0,
            "change_reason": "测试新增",
        },
    )
    assert r_put.status_code == 200
    assert r_put.json()["data"]["revision"] == 1

    # 乐观锁冲突 -> 409
    r_conflict = client.put(
        "/api/v1/qc/reference-catalogs/special_antimicrobial/items",
        json={"name": "新药2", "expected_revision": 0},
    )
    assert r_conflict.status_code == 409
    assert r_conflict.json()["detail"]["current_revision"] == 1

    # 2. 只读角色（qc_staff / dept_qc / dept_director）：可读本院（can_edit=False），不可跨院，不可写入
    for uid, role in (
        ("u_qc_staff", "qc_staff"),
        ("u_dept_qc", "dept_qc"),
        ("u_dept_dir", "dept_director"),
    ):
        principal.update({"user_id": uid, "roles": [role]})
        r_ro = client.get("/api/v1/qc/reference-catalogs")
        assert r_ro.status_code == 200, uid
        assert r_ro.json()["data"]["can_edit"] is False
        assert client.get("/api/v1/qc/reference-catalogs?institute_id=HOSP-B").status_code == 403
        assert (
            client.put(
                "/api/v1/qc/reference-catalogs/special_antimicrobial/items",
                json={"name": "越权药"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/qc/reference-catalogs/special_antimicrobial/reset",
                json={},
            ).status_code
            == 403
        )

    # 3. 纯 doctor -> 全部 403（即使 JWT 伪造 admin 也无效，因为后端只信持久账号）
    principal.update({"user_id": "u_doctor", "roles": ["admin"]})
    assert client.get("/api/v1/qc/reference-catalogs").status_code == 403

    # 4. 演示账号：可读但 can_edit=False，写入 403
    principal.update({"user_id": "u_demo", "roles": ["admin"], "is_demo_account": True})
    r_demo = client.get("/api/v1/qc/reference-catalogs")
    assert r_demo.status_code == 200
    assert r_demo.json()["data"]["can_edit"] is False
    assert (
        client.put(
            "/api/v1/qc/reference-catalogs/special_antimicrobial/items",
            json={"name": "演示写入"},
        ).status_code
        == 403
    )

    # 5. 全局管理员（sync_admin / 未绑定院区 admin）：不传 institute_id 预览基线，写入不传 institute_id 报 422，显式传 institute_id 可写
    principal.clear()
    principal.update({"user_id": "u_sync", "roles": ["sync_admin"]})
    r_global_preview = client.get("/api/v1/qc/reference-catalogs")
    assert r_global_preview.status_code == 200
    assert r_global_preview.json()["data"]["institute_id"] == ""
    assert r_global_preview.json()["data"]["can_edit"] is False
    assert "HOSP-A" in r_global_preview.json()["data"]["available_institutes"]

    assert (
        client.put(
            "/api/v1/qc/reference-catalogs/invasive_procedure/items",
            json={"code": "P99", "name": "未选院区写入"},
        ).status_code
        == 422
    )
    r_global_write = client.put(
        "/api/v1/qc/reference-catalogs/invasive_procedure/items",
        json={"institute_id": "HOSP-B", "code": "P99", "name": "经皮肾镜造瘘术"},
    )
    assert r_global_write.status_code == 200
    assert r_global_write.json()["data"]["institute_id"] == "HOSP-B"

    # 6. CSV 模板下载与 multipart CSV 导入
    r_tpl = client.get("/api/v1/qc/reference-catalogs/invasive_procedure/template")
    assert r_tpl.status_code == 200
    assert "text/csv" in r_tpl.headers["content-type"]

    csv_bytes = "操作编码,操作名称,状态,备注\nP98,经皮肺穿刺活检术,active,批量导入\n".encode("utf-8-sig")
    r_imp = client.post(
        "/api/v1/qc/reference-catalogs/invasive_procedure/import",
        files={"file": ("invasive.csv", io.BytesIO(csv_bytes), "text/csv")},
        data={"mode": "merge", "institute_id": "HOSP-B", "expected_revision": "1"},
    )
    assert r_imp.status_code == 200
    assert r_imp.json()["data"]["added"] == 1

    # 7. 旧接口 GET /api/v1/qc/sichuan/surgery-procedure-catalog 向后兼容且反映本院覆盖
    principal.update({"user_id": "u_bound_admin", "roles": ["admin"]})
    r_surg_put = client.put(
        "/api/v1/qc/reference-catalogs/surgery_procedure/items",
        json={
            "code": "HOSP-99.01",
            "name": "本院定制四级手术测试项",
            "category": "手术",
            "effective_level": "四级",
        },
    )
    assert r_surg_put.status_code == 200

    r_legacy = client.get(
        "/api/v1/qc/sichuan/surgery-procedure-catalog",
        params={"keyword": "HOSP-99.01"},
    )
    assert r_legacy.status_code == 200
    legacy_data = r_legacy.json()["data"]
    assert legacy_data["total"] == 1
    assert legacy_data["items"][0]["code"] == "HOSP-99.01"
    assert legacy_data["items"][0]["effective_level"] == "四级"
    assert legacy_data["items"][0]["source_label"] == "本院新增"

"""只在隔离回环 PG 集群上验证 065 -> 066 -> 067 -> 068 升级、应用启动、历史结果可读与备份恢复。"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import http.client
import importlib.util
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
from urllib.parse import urlsplit, unquote
from uuid import uuid4

import psycopg2
from dotenv import dotenv_values


REVISION_065 = "20261112_000065"
REVISION_068 = "20261215_000068"
TEST_RULES = ["LX0609-01-01-01", "LX0609-09-01-01"]


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _pg_env(url: str, *, database: str | None = None) -> dict[str, str]:
    parts = urlsplit(url.replace("postgresql+psycopg2://", "postgresql://"))
    env = os.environ.copy()
    env.update(
        PGHOST=parts.hostname or "127.0.0.1",
        PGPORT=str(parts.port or 5432),
        PGUSER=unquote(parts.username or ""),
        PGPASSWORD=unquote(parts.password or ""),
        PGDATABASE=database or parts.path.lstrip("/"),
    )
    return env


def bootstrap_to_revision(
    *,
    root: Path,
    kit: Path,
    env_file: Path,
    target_revision: str,
) -> None:
    """用真实前置结构 + Alembic 迁移初始化到指定历史版本（不伪造 alembic_version）。"""
    cfg = dotenv_values(env_file)
    url = cfg["DATABASE_URL"].replace("postgresql+psycopg2://", "postgresql://")
    transfer = load_module("bootstrap_transfer", kit / "deploy/sample_set_transfer.py")
    jobs = load_module("bootstrap_jobs", kit / "deploy/job_schema.py")
    prereq = json.loads((kit / "deploy/legacy-bootstrap-schema.json").read_text(encoding="utf-8"))

    conn = psycopg2.connect(url)
    try:
        with conn.cursor() as cur:
            cur.execute("CREATE SCHEMA IF NOT EXISTS qc")
            for table in prereq["tables"]:
                cur.execute("SELECT to_regclass(%s)", (f"{table['schema']}.{table['name']}",))
                if not cur.fetchone()[0]:
                    transfer.create_material(cur, table)
            jobs.ensure_job_owner(cur, transfer)
        conn.commit()
    finally:
        conn.close()

    backend = root / "current/backend"
    env = os.environ.copy()
    for key, value in cfg.items():
        if value is not None:
            env[key] = value
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["ENV"] = "production"
    res = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", "upgrade", target_revision],
        cwd=backend,
        env=env,
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"alembic_upgrade_{target_revision}_failed: {res.stderr[-800:]}")

    # 补齐既有运行时表（样本池、规则草稿、任务表与 11 张公共 Bundle 表）。
    init_code = """
import os, sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
from app.services import custom_qc_sample_pool_service as pool
from app.services import custom_qc_workspace_service as workspace
for fn in (
    pool._sample_pools_table,
    pool._sample_pool_items_table,
    pool._sample_pool_sync_jobs_table,
    pool._sample_validation_batch_job_status_table,
    workspace._drafts_table,
    workspace._batch_jobs_table,
):
    fn()
"""
    res = subprocess.run(
        [sys.executable, "-B", "-c", init_code],
        cwd=backend,
        env=env,
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"runtime_tables_init_failed: {res.stderr[-800:]}")

    bundle_schema = json.loads(
        (kit / "deploy/runtime-bundle-schema.json").read_text(encoding="utf-8")
    )
    conn = psycopg2.connect(url)
    try:
        with conn.cursor() as cur:
            for table in bundle_schema["tables"]:
                cur.execute("SELECT to_regclass(%s)", ("public." + table["name"],))
                if not cur.fetchone()[0]:
                    transfer.create_material(cur, table)
        conn.commit()
    finally:
        conn.close()


def _synthetic_rule_item(rule_id: str, identity: dict[str, str]) -> dict:
    from app.services.luxian_0609.basic_timeliness_customer_projection import (
        safe_basic_timeliness_customer_display_facts,
    )

    if rule_id == "LX0609-01-01-01":
        facts = safe_basic_timeliness_customer_display_facts(
            rule_id=rule_id,
            raw={
                "failure_kind": "timeliness_requirement_satisfied",
                "target_document": "admission_record",
                "source_label": "入院记录",
                "timeliness_state": "within",
                "threshold_hours": 24,
                "elapsed_hours": 1.0,
            },
        )
    else:
        facts = safe_basic_timeliness_customer_display_facts(
            rule_id=rule_id,
            raw={
                "failure_kind": "timeliness_requirement_satisfied",
                "target_document": "rescue_record",
                "source_label": "抢救记录",
                "timeliness_state": "within",
                "threshold_hours": 6,
                "elapsed_hours": 2.0,
            },
        )
    assert facts is not None
    return {
        "schema_version": "lx0609-customer-result-v2",
        "rule_id": rule_id,
        "rule_code": rule_id,
        "status": "compliant",
        "result_status": "compliant",
        "display_status": "compliant",
        "is_compliant": True,
        "reason_code": "requirement_satisfied",
        "conclusion": f"合成验收通过-{rule_id}",
        "suggestion": "",
        "customer_display_facts": facts,
        "record_id": identity["visit_id"],
        **identity,
    }


def seed_synthetic_065_state(
    *,
    root: Path,
    env_file: Path,
) -> dict[str, str]:
    """向 065 合成库写入账号、材料副本登记、已完成批任务及已发布 Canonical 结果。"""
    cfg = dotenv_values(env_file)
    for key, value in cfg.items():
        if value is not None:
            os.environ[key] = value
    os.environ["ENV"] = "production"
    backend = root / "current/backend"
    if str(backend) not in sys.path:
        sys.path.insert(0, str(backend))

    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session
    from app.core.security import get_password_hash
    from app.services import clinical_sources, custom_qc_workspace_service as workspace
    from app.services.qc_workspace.canonical_result_store import (
        CanonicalResultStore,
        envelope_item_from_rule_result,
    )

    url = cfg["DATABASE_URL"].replace("postgresql+psycopg2://", "postgresql://")
    engine = create_engine(url)
    admin_password = secrets.token_urlsafe(18)
    mgr_password = secrets.token_urlsafe(18)
    admin_id = str(uuid4())
    mgr_id = str(uuid4())
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    now_tz = datetime.now(timezone.utc)

    home_identity = {
        "institute_id": "SYN-HOSP-065",
        "patient_id": "pdfp_syn065_home",
        "visit_id": "pdfv_syn065_home",
    }
    other_identity = {
        "institute_id": "SYN-OTHER-065",
        "patient_id": "pdfp_syn065_other",
        "visit_id": "pdfv_syn065_other",
    }

    try:
        with engine.begin() as conn:
            # 验证当前版本确为 065，且 066/067 新增对象尚不存在。
            versions = conn.execute(text("SELECT version_num FROM public.alembic_version")).scalars().all()
            assert versions == [REVISION_065], versions
            assert conn.execute(text("SELECT to_regclass('qc.qc_evaluation_items')")).scalar() is None
            assert conn.execute(text("SELECT to_regclass('sys.llm_call_daily_stats')")).scalar() is None
            has_tv = conn.execute(
                text(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_schema='sys' AND table_name='sys_users' AND column_name='token_version'"
                )
            ).first()
            assert has_tv is None

            # 1) 两个合成账号：全局管理员 + 机构受限质控主任。
            conn.execute(
                text(
                    "INSERT INTO sys.sys_users"
                    "(id,username,email,password_hash,display_name,role,roles_json,institute_id,is_active,created_at,updated_at) "
                    "VALUES (:id,:u,NULL,:pw,:dn,:role,:roles,:inst,true,now(),now())"
                ),
                [
                    {
                        "id": admin_id,
                        "u": "upgrade_admin",
                        "pw": get_password_hash(admin_password),
                        "dn": "合成升级管理员",
                        "role": "admin",
                        "roles": json.dumps(["admin", "sync_admin"]),
                        "inst": None,
                    },
                    {
                        "id": mgr_id,
                        "u": "upgrade_mgr",
                        "pw": get_password_hash(mgr_password),
                        "dn": "合成机构质控主任",
                        "role": "qc_manager",
                        "roles": json.dumps(["qc_manager"]),
                        "inst": "SYN-HOSP-065",
                    },
                ],
            )

            # 2) 合成验证材料批次与两条副本登记（确保在默认 fixed_donghua_cdm 模式下历史结果可直接通过路由只读访问）。
            batch_id = str(uuid4())
            conn.execute(
                text(
                    "INSERT INTO qc.validation_material_batches"
                    "(id,source_pool_id,target_pool_id,storage_schema,archive_sha256,plan_sha256,state,manifest,created_at) "
                    "VALUES (:id,:sp,:tp,'pdfmat_065000000001',:a,:p,'ready',CAST(:m AS jsonb),:ts)"
                ),
                {
                    "id": batch_id,
                    "sp": str(uuid4()),
                    "tp": str(uuid4()),
                    "a": "a" * 64,
                    "p": "b" * 64,
                    "m": json.dumps({"synthetic": True}),
                    "ts": now_tz,
                },
            )
            for sample_idx, identity in enumerate((home_identity, other_identity), start=1):
                conn.execute(
                    text(
                        "INSERT INTO qc.validation_material_copies"
                        "(id,batch_id,sample,source_item_id,institute_id,source_patient_id,source_visit_id,patient_id,visit_id,identity_map) "
                        "VALUES (:id,:bid,:sample,:sid,:inst,:sp,:sv,:p,:v,CAST(:imap AS jsonb))"
                    ),
                    {
                        "id": str(uuid4()),
                        "bid": batch_id,
                        "sample": f"S0{sample_idx}",
                        "sid": str(uuid4()),
                        "inst": identity["institute_id"],
                        "sp": f"ORIG-P-{sample_idx}",
                        "sv": f"ORIG-V-{sample_idx}",
                        "p": identity["patient_id"],
                        "v": identity["visit_id"],
                        "imap": json.dumps({"entities": {}}),
                    },
                )

        # 3) 写入已完成批任务与 HMAC 签名的 Canonical 结果信封。
        jobs_table = workspace._batch_jobs_table(readonly=True)
        envelopes_table = workspace._record_result_envelopes_table()
        proj_key = workspace.customer_safe_projection_key()
        with Session(engine) as session:
            for job_id, owner_id, identity in (
                ("syn-065-job-home", mgr_id, home_identity),
                ("syn-065-job-other", admin_id, other_identity),
            ):
                items = [_synthetic_rule_item(rule, identity) for rule in TEST_RULES]
                filters = {
                    "rule_set_key": "luxian_0609_qc_v1",
                    "rule_set_version": "2026-06-09",
                    "scoped_customer_rule_ids": TEST_RULES,
                    "rule_ids": TEST_RULES,
                    "record_refs": [identity],
                    "selected_rule_ids": [],
                    clinical_sources.TASK_KEY: clinical_sources.legacy_snapshot(),
                }
                summary = {
                    "rule_set_key": "luxian_0609_qc_v1",
                    "rule_set_version": "2026-06-09",
                    "execution_status": "completed",
                    "rule_results": [
                        {"rule_code": item["rule_id"], "items": [item]} for item in items
                    ],
                }
                row = {
                    "id": job_id,
                    "draft_id": "sichuan-rule-library",
                    "rule_code": "LX0609",
                    "rule_name": "合成065历史任务",
                    "status": "completed",
                    "filters_json": json.dumps(filters, ensure_ascii=False),
                    "record_ids_json": json.dumps([identity["visit_id"]]),
                    "summary_json": json.dumps(summary, ensure_ascii=False),
                    "items_json": json.dumps(items, ensure_ascii=False),
                    "failed_records_json": "[]",
                    "created_by": owner_id,
                    "created_at": now,
                    "updated_at": now,
                    "finished_at": now,
                }
                session.execute(jobs_table.insert().values(**row))
                CanonicalResultStore(envelopes_table).replace_for_job(
                    session,
                    job_row=row,
                    items=items,
                    now=now,
                    projector=lambda item: envelope_item_from_rule_result(item, hmac_key=proj_key),
                    projection_key=proj_key,
                )
            session.commit()
    finally:
        engine.dispose()

    return {
        "admin_id": admin_id,
        "admin_password": admin_password,
        "mgr_id": mgr_id,
        "mgr_password": mgr_password,
    }


def _http_json(port: int, method: str, path: str, *, body: dict | None = None, token: str | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    headers = {}
    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        conn.request(method, path, payload, headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {"raw": raw}
        return resp.status, parsed
    finally:
        conn.close()


def verify_app_on_upgraded_068(
    *,
    root: Path,
    kit: Path,
    env_file: Path,
    creds: dict[str, str],
    api_port: int,
) -> dict:
    """以真实生产模式启动 uvicorn 对接升级后的 068 库，核验启动、原账号权限及历史结果可读。"""
    cfg = dotenv_values(env_file)
    env = os.environ.copy()
    for key, value in cfg.items():
        if value is not None:
            env[key] = value
    env["ENV"] = "production"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    backend = root / "current/backend"
    log_path = kit / "upgrade-065-to-068-api-smoke.log"
    log_file = log_path.open("wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(api_port)],
        cwd=backend,
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    try:
        runtime_info = None
        for _ in range(45):
            if proc.poll() is not None:
                log_file.flush()
                raise RuntimeError("upgraded_api_exited_early:\n" + log_path.read_text(errors="replace")[-1200:])
            try:
                status, data = _http_json(api_port, "GET", "/api/v1/runtime-build")
                if status == 200:
                    runtime_info = data
                    break
            except OSError:
                pass
            time.sleep(0.5)
        if runtime_info is None:
            raise RuntimeError("upgraded_api_startup_timeout")

        # 1) 验证原账号登录与角色/机构权限保留。
        status, admin_login = _http_json(
            api_port, "POST", "/api/v1/auth/login",
            body={"account": "upgrade_admin", "password": creds["admin_password"]},
        )
        assert status == 200, (status, admin_login)
        admin_token = (admin_login.get("data") or admin_login)["access_token"]
        status, admin_me = _http_json(api_port, "GET", "/api/v1/auth/me", token=admin_token)
        assert status == 200, (status, admin_me)
        admin_payload = admin_me.get("data") or admin_me
        assert {"admin", "sync_admin"} <= set(admin_payload.get("roles") or []), admin_payload
        assert not admin_payload.get("institute_id"), admin_payload

        status, mgr_login = _http_json(
            api_port, "POST", "/api/v1/auth/login",
            body={"account": "upgrade_mgr", "password": creds["mgr_password"]},
        )
        assert status == 200, (status, mgr_login)
        mgr_token = (mgr_login.get("data") or mgr_login)["access_token"]
        status, mgr_me = _http_json(api_port, "GET", "/api/v1/auth/me", token=mgr_token)
        assert status == 200, (status, mgr_me)
        mgr_payload = mgr_me.get("data") or mgr_me
        assert set(mgr_payload.get("roles") or []) == {"qc_manager"}, mgr_payload
        assert mgr_payload.get("institute_id") == "SYN-HOSP-065", mgr_payload

        # 2) 验证历史批任务列表与已保存 Canonical 结果可读，且跨院隔离仍生效。
        status, jobs_resp = _http_json(
            api_port, "GET", "/api/v1/qc/sichuan/workspace/batch-jobs", token=admin_token,
        )
        assert status == 200, (status, jobs_resp)
        job_ids = {item["id"] for item in ((jobs_resp.get("data") or {}).get("items") or [])}
        assert {"syn-065-job-home", "syn-065-job-other"} <= job_ids, job_ids

        home_url = "/api/v1/qc/sichuan/workspace/records/pdfv_syn065_home/latest-result?institute_id=SYN-HOSP-065&patient_id=pdfp_syn065_home"
        other_url = "/api/v1/qc/sichuan/workspace/records/pdfv_syn065_other/latest-result?institute_id=SYN-OTHER-065&patient_id=pdfp_syn065_other"

        status, home_res = _http_json(api_port, "GET", home_url, token=mgr_token)
        assert status == 200, (status, home_res)
        home_data = home_res.get("data") or home_res
        assert home_data.get("job_id") == "syn-065-job-home", home_data
        assert len(home_data.get("items") or []) == len(TEST_RULES), home_data

        # 机构受限账号读取外院已保存结果必须继续返回 403；全局管理员返回 200。
        status, forbidden_res = _http_json(api_port, "GET", other_url, token=mgr_token)
        assert status == 403, (status, forbidden_res)
        status, other_res = _http_json(api_port, "GET", other_url, token=admin_token)
        assert status == 200, (status, other_res)
        assert (other_res.get("data") or other_res).get("job_id") == "syn-065-job-other"

        return {
            "runtime_build": runtime_info,
            "accounts_verified": ["upgrade_admin", "upgrade_mgr"],
            "historical_result_rules": len(home_data.get("items") or []),
            "cross_institute_403_preserved": True,
        }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        log_file.close()


def verify_backup_restore_to_065(
    *,
    kit: Path,
    url: str,
    backup_path: Path,
    pg_bin: Path,
) -> dict:
    """把升级前自动生成的 before-upgrade-*.dump 恢复到干净新库，证实可完整回到 065。"""
    restore_db = "medqc_business_restore_065"
    admin_env = _pg_env(url, database="postgres")
    # 以 postgres 超级用户或建库角色创建干净空恢复库（仅用于合成集群演练）。
    parts = urlsplit(url.replace("postgresql+psycopg2://", "postgresql://"))
    super_env = os.environ.copy()
    super_env.update(
        PGHOST=parts.hostname or "127.0.0.1",
        PGPORT=str(parts.port or 5432),
        PGDATABASE="postgres",
    )
    if os.environ.get("MEDQC_PG_SUPERUSER"):
        super_env["PGUSER"] = os.environ["MEDQC_PG_SUPERUSER"]
    psql = str(pg_bin / ("psql.exe" if os.name == "nt" else "psql"))
    pg_restore = str(pg_bin / ("pg_restore.exe" if os.name == "nt" else "pg_restore"))

    subprocess.run(
        [psql, "-v", "ON_ERROR_STOP=1", "-c", f"DROP DATABASE IF EXISTS {restore_db}"],
        env=super_env,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [psql, "-v", "ON_ERROR_STOP=1", "-c", f"CREATE DATABASE {restore_db} OWNER medqc_business_app ENCODING 'UTF8'"],
        env=super_env,
        check=True,
        capture_output=True,
    )
    restore_env = _pg_env(url, database=restore_db)
    res = subprocess.run(
        [pg_restore, "--no-owner", "--no-privileges", "--exit-on-error", "-d", restore_db, str(backup_path)],
        env=restore_env,
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"pg_restore_failed: {res.stderr[-800:]}")

    restore_url = url.rsplit("/medqc_business", 1)[0] + f"/{restore_db}"
    conn = psycopg2.connect(restore_url)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT version_num FROM public.alembic_version")
            versions = [r[0] for r in cur.fetchall()]
            assert versions == [REVISION_065], versions
            cur.execute("SELECT to_regclass('qc.qc_evaluation_items')")
            assert cur.fetchone()[0] is None
            cur.execute(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema='sys' AND table_name='sys_users' AND column_name='token_version'"
            )
            assert cur.fetchone() is None
            cur.execute("SELECT username, role, institute_id FROM sys.sys_users ORDER BY username")
            users = cur.fetchall()
            assert users == [
                ("upgrade_admin", "admin", None),
                ("upgrade_mgr", "qc_manager", "SYN-HOSP-065"),
            ], users
            cur.execute("SELECT count(*) FROM qc.custom_qc_batch_jobs WHERE id IN ('syn-065-job-home','syn-065-job-other')")
            assert cur.fetchone()[0] == 2
            cur.execute("SELECT count(*) FROM qc.luxian_0609_record_result_envelopes WHERE root_job_id IN ('syn-065-job-home','syn-065-job-other')")
            assert cur.fetchone()[0] == 2
    finally:
        conn.close()
    return {"restored_database": restore_db, "restored_revision": REVISION_065, "backup_bytes": backup_path.stat().st_size}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--kit", type=Path, required=True)
    parser.add_argument("--api-port", type=int, default=8002)
    parser.add_argument("--pg-bin", type=Path, default=None)
    args = parser.parse_args()

    env_file = args.root / "config/business.env"
    cfg = dotenv_values(env_file)
    url = cfg["DATABASE_URL"].replace("postgresql+psycopg2://", "postgresql://")
    parts = urlsplit(url)
    if (
        parts.hostname != "127.0.0.1"
        or parts.port != 55499
        or parts.path != "/medqc_business"
    ):
        raise RuntimeError("disposable_upgrade_cluster_55499_required")

    pg_bin = args.pg_bin or (args.kit / "tools/pg16")

    # 1) 从真实迁移构建 065 库并写入合成账号、任务与已保存质控结果。
    bootstrap_to_revision(root=args.root, kit=args.kit, env_file=env_file, target_revision=REVISION_065)
    creds = seed_synthetic_065_state(root=args.root, env_file=env_file)

    # 2) 用拟交付的 db-admin.py migrate 命令执行真实 065 -> 066 -> 067 -> 068 迁移与备份。
    mig = subprocess.run(
        [sys.executable, "-B", str(args.kit / "deploy/db-admin.py"), "migrate", "--root", str(args.root)],
        capture_output=True,
        text=True,
    )
    if mig.returncode != 0:
        priv = args.root / "logs/migration-private.log"
        detail = priv.read_text(errors="replace")[-1200:] if priv.is_file() else ""
        raise RuntimeError(f"db_admin_migrate_failed: {mig.stderr}\n{detail}")
    mig_payload = json.loads(mig.stdout.splitlines()[0])
    assert mig_payload.get("migrated") is True, mig_payload
    backup_path = Path(mig_payload["backup"])
    assert backup_path.is_file() and backup_path.stat().st_size > 0, backup_path

    # 3) 运行 db-admin.py check 核验只读模式检查通过。
    chk = subprocess.run(
        [sys.executable, "-B", str(args.kit / "deploy/db-admin.py"), "check", "--root", str(args.root)],
        capture_output=True,
        text=True,
    )
    if chk.returncode != 0:
        raise RuntimeError(f"db_admin_check_failed: {chk.stderr}")

    # 4) 核验 068 版本、066/067/068 新增结构与原账号/历史数据完整保留。
    conn = psycopg2.connect(url)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT version_num FROM public.alembic_version")
            versions = [r[0] for r in cur.fetchall()]
            assert versions == [REVISION_068], versions
            for table in ("qc.mdt_material", "qc.mdt_material_event"):
                cur.execute("SELECT to_regclass(%s)", (table,))
                assert cur.fetchone()[0] is not None, table
            cur.execute("SELECT to_regclass('qc.qc_evaluation_items')")
            assert cur.fetchone()[0] is not None
            cur.execute("SELECT to_regclass('sys.llm_call_daily_stats')")
            assert cur.fetchone()[0] is not None
            cur.execute(
                "SELECT username, role, roles_json, institute_id, token_version "
                "FROM sys.sys_users ORDER BY username"
            )
            rows = cur.fetchall()
            assert rows == [
                ("upgrade_admin", "admin", json.dumps(["admin", "sync_admin"]), None, 1),
                ("upgrade_mgr", "qc_manager", json.dumps(["qc_manager"]), "SYN-HOSP-065", 1),
            ], rows
            cur.execute("SELECT count(*) FROM qc.custom_qc_batch_jobs WHERE id IN ('syn-065-job-home','syn-065-job-other')")
            assert cur.fetchone()[0] == 2
            cur.execute("SELECT count(*) FROM qc.luxian_0609_record_result_envelopes WHERE root_job_id IN ('syn-065-job-home','syn-065-job-other')")
            assert cur.fetchone()[0] == 2
    finally:
        conn.close()

    # 5) 启动真实生产应用核验账号登录、权限与历史结果接口可读。
    app_report = verify_app_on_upgraded_068(
        root=args.root,
        kit=args.kit,
        env_file=env_file,
        creds=creds,
        api_port=args.api_port,
    )

    # 6) 演练备份恢复：确认 before-upgrade-*.dump 可恢复出干净的 065 业务库。
    restore_report = verify_backup_restore_to_065(
        kit=args.kit,
        url=url,
        backup_path=backup_path,
        pg_bin=pg_bin,
    )

    report = {
        "upgraded_from": REVISION_065,
        "upgraded_to": REVISION_068,
        "db_admin_migrate_and_check": True,
        "app_started_on_068": True,
        "accounts_and_permissions_preserved": True,
        "historical_results_readable": True,
        "backup_restore_to_065_verified": True,
        "model_calls": 0,
        "app": app_report,
        "restore": restore_report,
    }
    (args.kit / "upgrade-065-to-068-smoke.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()

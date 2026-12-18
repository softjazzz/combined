"""从安装包的真实服务入口启动独立进程，只使用合成 PG 与回环地址。"""

import json
import os
import socket
import subprocess
import sys
import time
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from test_clinical_daily_postgres import write
from test_delivery_postgres import ROOT, databases, synthetic_pg  # noqa: F401


def test_service_entry(databases, tmp_path):  # noqa: F811
    (_, _, db), _ = databases
    for migration in sorted((ROOT / "control_migrations").glob("*.sql")):
        write(db, migration.read_text("utf8"))
    service_cycle(db, tmp_path)


def service_cycle(db, tmp_path, root=ROOT, *, provision=True, revision=None, retries=0):
    tmp_path.mkdir(exist_ok=True)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    token = uuid4().hex
    tokens = tmp_path / "tokens.json"
    tokens.write_text(
        json.dumps({"tokens": [{"token": token, "actor_id": "test", "permissions": ["read"]}]})
    )
    secret = tmp_path / "test.pgpass"
    secret.write_text(f"127.0.0.1:{db.port}:*:*:synthetic")
    secret.chmod(0o600)
    bindings = tmp_path / "bindings.json"
    bindings.write_text(
        json.dumps(
            {
                "daily_dual": {
                    "state_directory": str(tmp_path),
                    "four_documents": True,
                    "discharge_roster": True,
                    "scan_from_day": "2026-12-08",
                    "late_four_from_day": "2026-12-16",
                    "visit_index": {
                        "business_institute": "B",
                        "clinical_institute": "C",
                        "first_discharge_day": "2026-12-03",
                        "approval_ref": "TEST-FOUR",
                        "target": "isolated",
                    },
                    "senior_directory_time": {"approval_ref": "TEST-SENIOR"},
                    "discharge_prescriptions": {
                        "from_day": "2026-12-17",
                        "approval_ref": "TEST-RX",
                    },
                }
            }
        )
    )
    commands = {}
    for role in ("api", "worker"):
        user = "medqc_job_" + role
        if provision:
            write(db, f"CREATE ROLE {user} LOGIN")
            write(db, f"GRANT USAGE ON SCHEMA sync_control TO {user}")
            write(db, f"GRANT SELECT,INSERT,UPDATE ON ALL TABLES IN SCHEMA sync_control TO {user}")
        cfg = tmp_path / (role + ".json")
        cfg.write_text(
            json.dumps(
                {
                    **(
                        {"catalog": {"accepted_manual": {"projection_revision": revision}}}
                        if revision
                        else {}
                    ),
                    "postgres": {
                        "host": "127.0.0.1",
                        "port": db.port,
                        "user": user,
                        "database": db.database,
                        "passfile": str(secret),
                    },
                    "api": {"tokens_file": str(tokens), "port": port},
                    "worker": {"bindings_file": str(bindings), "automatic_retries": retries},
                }
            )
        )
        commands[role] = [
            sys.executable,
            str(root / "tools/run_sync_control.py"),
            "--config",
            str(cfg),
            role,
        ]
    # 禁止借用其他 release 或源码目录。服务子进程只使用独立服务环境，避免 pytest 的依赖遮蔽。
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    with subprocess.Popen(commands["api"], cwd=root, env=env) as api:
        try:
            req = Request(
                f"http://127.0.0.1:{port}/health/ready",
                headers={"Authorization": "Bearer " + token},
            )
            opener = build_opener(ProxyHandler({}))
            for _ in range(100):
                assert api.poll() is None
                try:
                    with opener.open(req, timeout=2) as r:
                        assert json.load(r)["ready"] is True
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                raise AssertionError("isolated_api_not_ready")
            run = subprocess.run(
                [*commands["worker"], "--once"],
                cwd=root,
                env=env,
                check=True,
                capture_output=True,
                timeout=20,
            )
            assert json.loads(run.stdout)["status"] == "idle"
            with subprocess.Popen(commands["worker"], cwd=root, env=env) as worker:
                try:
                    time.sleep(2)
                    assert worker.poll() is None and api.poll() is None
                finally:
                    worker.terminate()
                    worker.wait(timeout=15)
                assert worker.returncode == 0
        finally:
            api.terminate()
            api.wait(timeout=15)

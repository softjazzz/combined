"""使用本机独占临时集群，真实登录业务读者，绝不使用现有数据库。"""

import hashlib
import json
import subprocess
import sys
from contextlib import closing

import check_cdm_reader as gate
import psycopg2
import pytest
from test_delivery_postgres import PORT, ROOT, synthetic_pg  # noqa: F401


def test_reader_upgrade(synthetic_pg, tmp_path):  # noqa: F811
    pg = {"host": "127.0.0.1", "port": PORT, "user": "postgres"}
    with closing(psycopg2.connect(**pg, dbname="postgres")) as admin:
        admin.autocommit = True
        with admin.cursor() as q:
            q.execute("SELECT current_setting('cluster_name')")
            assert q.fetchone()[0] == "delivery_synthetic"
            q.execute("CREATE DATABASE medqc_sync_cdm")
            q.execute("CREATE ROLE medqc_cdm_ro LOGIN")
            q.execute("CREATE ROLE medqc_business_app LOGIN")

    files = {
        "contracts/accepted-manual-contract.json": b'{"interfaces":[{"publish_target":"cdm.mr"}]}',
        "target_migrations/new.sql": b'CREATE TABLE IF NOT EXISTS "cdm"."future_doc" (k int);',
    }
    files[gate.TOOL] = (ROOT / gate.TOOL).read_bytes()
    tables = gate.required_tables(files)
    assert "future_doc" in tables
    files["MANIFEST.json"] = json.dumps(
        {
            "cdm_reader_gate": {
                "tables": tables,
                "reader": gate.ROLE,
                "required": True,
                "tool": gate.TOOL,
            }
        }
    ).encode()
    for name, data in files.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_bytes(data)
    (tmp_path / "CHECKSUMS.txt").write_text(
        "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in files.items())
    )
    secret = tmp_path / "test.pgpass"
    secret.write_text("127.0.0.1:*:*:medqc_cdm_ro:test")
    secret.chmod(0o600)
    evidence = tmp_path / "report.json"

    def run(phase="before", ok=False):
        proc = subprocess.run(
            [
                sys.executable,
                "-IB",
                str(ROOT / gate.TOOL),
                phase,
                "--release",
                str(tmp_path),
                "--passfile",
                str(secret),
                "--host",
                pg["host"],
                "--port",
                str(PORT),
            ],
            capture_output=True,
            timeout=20,
        )
        assert proc.returncode == (0 if ok else 1), (proc.stdout, proc.stderr)
        assert not proc.stderr and b"PRIVATE" not in proc.stdout
        evidence.write_bytes(proc.stdout)
        report = json.loads(proc.stdout)
        assert report["ok"] is ok
        return report

    with closing(psycopg2.connect(**pg, dbname=gate.DATABASE)) as admin:
        admin.autocommit = True
        with admin.cursor() as q:
            q.execute("""CREATE SCHEMA cdm; CREATE SCHEMA sync_material;
                    CREATE TABLE cdm.mr(k int); CREATE TABLE cdm.surgery_record(k int);
                    GRANT USAGE ON SCHEMA cdm TO medqc_cdm_ro;
                    GRANT SELECT ON ALL TABLES IN SCHEMA cdm TO medqc_cdm_ro""")
            q.execute((ROOT / "candidate_setup/clinical-rx.sql").read_text(encoding="utf8"))
            q.execute("GRANT SELECT ON ALL TABLES IN SCHEMA cdm TO medqc_business_app")
            denied = run()["tables"]
            assert denied[gate.HEADER]["reason"] == denied[gate.ITEM]["reason"] == "select_denied"
            assert denied["future_doc"]["reason"] == "missing"
            with pytest.raises(ValueError):
                gate.require_report(tmp_path, evidence)
            q.execute(files["target_migrations/new.sql"])
            q.execute("GRANT SELECT ON ALL TABLES IN SCHEMA cdm TO medqc_cdm_ro")
            assert run(ok=True)["rx"]["headers"] == 0
            gate.require_report(tmp_path, evidence)
            good = json.loads(evidence.read_bytes())
            for changes in ({"release": "other"}, {"checked": 0}, {"reader": "medqc_business_app"}):
                evidence.write_text(json.dumps(dict(good, **changes)))
                with pytest.raises(ValueError):
                    gate.require_report(tmp_path, evidence)
            run("after")
            q.execute("""INSERT INTO cdm.inpat_prescription
                    (institute_id,patient_id,visit_id,prescription_id,order_type,order_status,is_deleted)
                    VALUES ('PRIVATE','PRIVATE','PRIVATE','PRIVATE','RX','valid','0')""")
            assert run("after")["rx"]["incomplete"] == 1
            q.execute("""INSERT INTO cdm.inpat_prescription_item
                    (institute_id,patient_id,visit_id,prescription_id,prescription_item_id,is_deleted)
                    SELECT 'PRIVATE','PRIVATE','PRIVATE','PRIVATE',n::text,'0'
                    FROM generate_series(1,2) n""")
            assert run("after", True)["rx"] == {
                "headers": 1,
                "items": 2,
                "orphans": 0,
                "incomplete": 0,
            }
            with pytest.raises(ValueError):
                gate.require_report(tmp_path, evidence)
            q.execute("GRANT UPDATE(k) ON cdm.future_doc TO medqc_cdm_ro")
            assert run()["tables"]["future_doc"]["reason"] == "write_allowed"
        with pytest.raises(ValueError):
            gate.readback(admin, tables, "before")

"""只在一次性合成集群运行；列分布为测试假设。"""

import json
import subprocess
import sys
from contextlib import closing

import check_cdm_reader as gate
import psycopg2
import pytest
from test_delivery_postgres import PORT, ROOT, synthetic_pg  # noqa: F401


def test_mixed_acl(synthetic_pg, tmp_path):  # noqa: F811
    pg = {"host": "127.0.0.1", "port": PORT, "user": "postgres"}
    with closing(psycopg2.connect(**pg, dbname="postgres")) as conn:
        conn.autocommit = True
        with conn.cursor() as q:
            q.execute("SHOW cluster_name")
            assert q.fetchone() == ("delivery_synthetic",)
            q.execute("CREATE DATABASE medqc_sync_cdm")
            q.execute("CREATE ROLE medqc_cdm_ro LOGIN")
    policy = json.loads((ROOT / gate.POLICY).read_bytes())
    tables = gate.required_tables(
        {
            "contracts/accepted-manual-contract.json": (
                ROOT / "contracts/accepted-manual-contract.json"
            ).read_bytes()
        }
    )
    assert len(tables) == 43
    subset = [
        "crisis_value_record",
        "death_record",
        "death_discussion",
        "transfer_in_record",
        "transfer_out_record",
        "docpat_commu_record",
        "newborn_record",
        "surgery_inventory_record",
        "surgery_risk_assessment",
    ]
    rest = [
        "daily_admission_record",
        "daily_death_record",
        "labtest_item",
        "mr_bloodtrans",
        "mr_customize",
        "mr_icu",
        "nursing_record",
        "outpat_record",
    ]
    assert set(rest) <= set(tables) - policy["sources"].keys()
    assert set(subset) <= set(tables) & policy["sources"].keys()
    password = tmp_path / "empty"
    password.touch(mode=0o600)

    def run(phase="before", ok=True):
        if (ROOT / "MANIFEST.json").exists():
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / gate.TOOL),
                    phase,
                    "--host",
                    pg["host"],
                    "--port",
                    str(PORT),
                    "--passfile",
                    str(password),
                ],
                capture_output=True,
                timeout=25,
            )
            r = json.loads(proc.stdout)
            assert proc.returncode == int(not ok), str(r.get("error")) + str(
                {
                    k: v.get("reason")
                    for k, v in r.get("tables", {}).items()
                    if v["status"] == "blocked"
                }
            )
            evidence = tmp_path / "gate.json"
            evidence.write_bytes(proc.stdout)
            if ok and phase == "before":
                gate.require_report(ROOT, evidence)
                r["checked"] += 1
                evidence.write_text(json.dumps(r))
                with pytest.raises(ValueError):
                    gate.require_report(ROOT, evidence)
            else:
                with pytest.raises(ValueError):
                    gate.require_report(ROOT, evidence)
        else:
            with closing(
                psycopg2.connect(host=pg["host"], port=PORT, user=gate.ROLE, dbname=gate.DATABASE)
            ) as c:
                r = gate.readback(c, tables, phase, policy=policy)
        assert r["ok"] is ok
        return r["tables"]

    with closing(psycopg2.connect(**pg, dbname=gate.DATABASE)) as conn:
        conn.autocommit = True
        with conn.cursor() as q:
            q.execute(
                "CREATE SCHEMA sync_material; CREATE SCHEMA cdm;"
                " GRANT USAGE ON SCHEMA cdm TO medqc_cdm_ro"
            )
            q.execute((ROOT / "candidate_setup/clinical-rx.sql").read_text(encoding="utf8"))
            fields = {}
            for t in tables:
                if t in (gate.HEADER, gate.ITEM):
                    continue
                cols = set(policy["sources"].get(t, {}).get("required", ["visit_id"])) | {
                    "document_id",
                    "private_extra",
                }
                fields[t] = cols - {"private_extra"}
                q.execute(
                    f"CREATE TABLE cdm.{t} (" + ",".join(k + " text" for k in sorted(cols)) + ")"
                )
            q.execute("GRANT SELECT ON ALL TABLES IN SCHEMA cdm TO medqc_cdm_ro")
            assert run("preflight")["labtest_master"]["deferred"] == [
                "received_datetime",
                "sample_datetime",
            ]
            assert run(ok=False)["labtest_master"]["reason"] == "columns_missing"
            for t in subset + rest:
                q.execute(f"REVOKE SELECT ON cdm.{t} FROM medqc_cdm_ro")
            for t in subset + rest[:1]:
                q.execute(
                    f"GRANT SELECT ({','.join(sorted(fields[t]))}) ON cdm.{t} TO medqc_cdm_ro"
                )
            rows = run("preflight")
            assert all(rows[t]["access"] == "column" for t in subset)
            assert all(rows[t]["status"] == "excluded" for t in rest)
            q.execute("REVOKE SELECT(patient_id) ON cdm.death_record FROM medqc_cdm_ro")
            assert run("preflight", False)["death_record"]["denied"] == ["patient_id"]
            q.execute("GRANT SELECT(patient_id) ON cdm.death_record TO medqc_cdm_ro")
            for n in ("sf03-exam", "sf03-lab", "anesthesia-method"):
                q.execute((ROOT / f"candidate_setup/{n}.sql").read_text(encoding="utf8"))
            rows = run()
            assert all(set(cols) <= set(rows[t]["projection"]) for t, cols in gate.NEW.items())
            q.execute("REVOKE SELECT ON cdm.inpat_prescription_item FROM medqc_cdm_ro")
            assert run(ok=False)[gate.ITEM]["reason"] == "select_denied"
            q.execute("GRANT SELECT ON ALL TABLES IN SCHEMA cdm TO medqc_cdm_ro")
            assert not run()["death_record"]["has_rows"]
            q.execute(
                "CREATE ROLE indirect;GRANT indirect TO medqc_cdm_ro;"
                "GRANT UPDATE(visit_id) ON cdm.mr TO indirect"
            )
            assert run(ok=False)["mr"]["reason"] == "write_allowed"

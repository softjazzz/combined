"""切换前和首次投递后，以独立业务读者登录；只返回表级统计。"""

import argparse
import hashlib
import json
import os
import re
import time
from contextlib import closing
from pathlib import Path

ROLE = "medqc_cdm_ro"
DATABASE = "medqc_sync_cdm"
HEADER = "inpat_prescription"
ITEM = "inpat_prescription_item"
TOOL = "tools/check_cdm_reader.py"


def required_tables(files):
    """只纳入正式合同、四类补缺及随包交付的正式建表脚本。"""
    contract = json.loads(files["contracts/accepted-manual-contract.json"])
    targets = {i["publish_target"] for i in contract["interfaces"]}
    targets.update({"cdm.surgery_record", "cdm." + HEADER, "cdm." + ITEM})
    for name, body in files.items():
        if not name.endswith(".sql") or not name.startswith(
            ("candidate_setup/", "target_migrations/")
        ):
            continue
        for table in re.findall(
            r'(?i)\bcreate\s+table\s+(?:if\s+not\s+exists\s+)?"?cdm"?\s*\.\s*"?([a-z_0-9]+)',
            body.decode("utf8"),
        ):
            targets.add("cdm." + table)
    if not all(re.fullmatch(r"cdm\.[a-z_][a-z0-9_]*", t) for t in targets):
        raise ValueError("invalid_target")
    return sorted(t[4:] for t in targets)


def scope(root):
    checks = (root / "CHECKSUMS.txt").read_bytes()
    files = {}
    for line in checks.decode().splitlines():
        digest, name = line.split("  ", 1)
        body = (root / name).read_bytes()
        if hashlib.sha256(body).hexdigest() != digest:
            raise ValueError("checksum")
        files[name] = body
    tables = required_tables(files)
    manifest = json.loads(files["MANIFEST.json"])
    required = manifest.get("cdm_reader_gate")
    if required is not None:
        if (
            required["tables"] != tables
            or required["required"] is not True
            or required["reader"] != ROLE
            or required["tool"] != TOOL
            or files[TOOL] != Path(__file__).read_bytes()
        ):
            raise ValueError("scope")
    else:
        # 兼容已上线、清单尚未声明读回检查的固定 RX01b 内包。
        if (
            manifest.get("package_revision") != "RX01b"
            or manifest["commit"] != "f5f6274002978a9d10b983f41c1b13114c519eb6"
        ):
            raise ValueError("scope")
    return hashlib.sha256(checks).hexdigest(), tables


POLICY = "tools/reader_policy.json"
NEW = {
    "exam_item_report": {"order_id"},
    "labtest_master": {"sample_datetime", "received_datetime"},
    "anesthesia_record": {"anesthesia_method"},
}


def policy_for(root):
    manifest = json.loads((root / "MANIFEST.json").read_bytes())
    expected = (manifest.get("cdm_reader_gate") or {}).get("policy_sha256")
    if not expected and manifest.get("projection_revision") == "final04+safecheck-v1":
        raise ValueError("safecheck_policy")
    if not expected and manifest.get("package_revision") != "SYNC-UPGRADE-FINAL-04":
        return None
    data = (root / POLICY).read_bytes()
    policy = json.loads(data)
    if (
        hashlib.sha256(data).hexdigest() != expected
        or policy["version"] != "primary-documents-v1"
        or not (set(NEW) | {HEADER, ITEM}) <= policy["sources"].keys()
    ):
        raise ValueError("reader_policy")
    if manifest.get("projection_revision") == "final04+safecheck-v1":
        from medqc_ingest.safecheck import FIELDS

        name = "surgery_safecheck_record"
        if not policy["sources"].get(name, {}).get("full"):
            raise ValueError("safecheck_policy")
        policy["additions"] = {name: set(FIELDS)}
    return policy


def summary(report):
    return hashlib.sha256(
        json.dumps({k: v for k, v in report.items() if k != "sha256"}, sort_keys=True).encode()
    ).hexdigest()


def check_access(q, tables, policy, phase):
    from psycopg2 import sql

    q.execute("""SELECT DISTINCT e.oid FROM pg_roles s
    JOIN pg_roles e ON pg_has_role(s.oid,e.oid,'USAGE')
    WHERE pg_has_role(current_user,s.oid,'SET')""")
    roles = [r[0] for r in q.fetchall()]
    q.execute(
        """SELECT EXISTS(SELECT FROM pg_roles r WHERE r.oid=ANY(%s) AND
        (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication OR
        has_database_privilege(r.oid,current_database(),'CREATE')
        OR has_schema_privilege(r.oid,'cdm','CREATE')
        OR r.rolname IN ('pg_read_all_data','pg_write_all_data','pg_execute_server_program',
        'pg_read_server_files','pg_write_server_files')
        OR r.oid IN (SELECT nspowner FROM pg_namespace WHERE nspname='cdm'
        UNION SELECT datdba FROM pg_database WHERE datname=current_database()
        UNION SELECT relowner FROM pg_class WHERE relnamespace='cdm'::regnamespace
        UNION SELECT proowner FROM pg_proc WHERE pronamespace='cdm'::regnamespace)))""",
        (roles,),
    )
    if not roles or q.fetchone()[0]:
        raise ValueError("unsafe_reader_role")
    results = {}
    for table in sorted(set(tables) | policy["sources"].keys()):
        spec = policy["sources"].get(table)
        row = results[table] = {"status": "blocked"}
        q.execute(
            """SELECT c.oid,has_table_privilege(c.oid,'SELECT'),row_security_active(c.oid),
        EXISTS(SELECT FROM pg_roles r WHERE r.oid=ANY(%s) AND
        (has_table_privilege(r.oid,c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
        OR has_any_column_privilege(r.oid,c.oid,'INSERT,UPDATE,REFERENCES')))
        FROM pg_class c WHERE relnamespace='cdm'::regnamespace AND relname=%s
        AND relkind IN ('r','p','v','m','f')""",
            (roles, table),
        )
        info = q.fetchone()
        if info and info[3]:
            row.update(reason="write_allowed", action="remove_write")
            continue
        if not spec:
            row.update(
                status="excluded",
                reason="policy_excluded"
                if table in policy["excluded"]
                else "outside_primary_scope",
            )
            continue
        if not info:
            row.update(reason="table_missing", action="check_supply")
            if table not in tables and table not in NEW:
                row.update(status="warning")
            continue
        oid, full, rls, _ = info
        if rls:
            row.update(reason="row_security_active")
            continue
        q.execute(
            """SELECT attname,has_column_privilege(attrelid,attnum,'SELECT') FROM pg_attribute
        WHERE attrelid=%s AND attnum>0 AND NOT attisdropped""",
            (oid,),
        )
        privileges = dict(q.fetchall())
        available = set(privileges)
        selected = available if spec["full"] else available.intersection(spec["projection"])
        if spec["alias"] and "document_status" not in available and "documentstatus" in available:
            selected.add("documentstatus")
        required = set(spec["required"])
        added = NEW.get(table, set()) | policy.get("additions", {}).get(table, set())
        selected = selected | ((required | added) & available)
        row["contract_gaps"] = sorted(set(spec["declared"]) - available - required)
        row["optional"] = spec["optional"]
        missing = required - available
        if phase == "preflight":
            row.update(deferred=sorted(added - available))
        else:
            missing.update(added - available)
        denied = sorted(k for k in selected if not privileges[k])
        row.update(
            access="table" if full else "column",
            missing=sorted(missing),
            denied=denied,
            projection=sorted(selected),
        )
        if missing or denied or not selected:
            row.update(
                reason="select_denied" if denied else "columns_missing",
                action="review_denied_columns" if denied else "check_schema",
            )
            continue
        name = sql.Identifier("cdm", table)
        cols = sql.SQL(",").join(map(sql.Identifier, sorted(selected)))
        q.execute(sql.SQL("SELECT {} FROM {} LIMIT 0").format(cols, name))
        q.execute(sql.SQL("SELECT EXISTS(SELECT {} FROM {})").format(cols, name))
        row.update(status="readable", columns=len(selected), has_rows=q.fetchone()[0])
    return results


def readback(conn, tables, phase, *, policy=None, anesthesia=False, exam=False, lab=False):
    from psycopg2 import sql

    conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
    with conn.cursor() as q:
        q.execute("""SELECT current_database(), session_user, current_user,
                    current_setting('transaction_read_only'), rolsuper, rolbypassrls,
                    has_schema_privilege('cdm','USAGE'),has_schema_privilege('cdm','CREATE')
                    FROM pg_roles WHERE rolname=current_user""")
        if q.fetchone() != (DATABASE, ROLE, ROLE, "on", False, False, True, False):
            raise ValueError("reader_identity_or_schema")
        if policy:
            result = check_access(q, tables, policy, phase)
        else:
            result = {}
            for table in tables:
                q.execute(
                    """SELECT has_table_privilege(c.oid,'SELECT'),
                             has_table_privilege(c.oid,'INSERT,UPDATE,DELETE,TRUNCATE')
                             OR has_any_column_privilege(c.oid,'INSERT,UPDATE'),
                             row_security_active(c.oid)
                             FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                             WHERE n.nspname='cdm' AND c.relname=%s
                             AND c.relkind IN ('r','p','v','m','f')""",
                    (table,),
                )
                acl = q.fetchone()
                if not acl or acl != (True, False, False):
                    result[table] = {
                        "status": "blocked",
                        "reason": (
                            "missing"
                            if not acl
                            else "select_denied"
                            if not acl[0]
                            else "write_allowed"
                            if acl[1]
                            else "row_security_active"
                        ),
                    }
                    continue
                name = sql.Identifier("cdm", table)
                q.execute(sql.SQL("SELECT * FROM {} LIMIT 0").format(name))
                columns = len(q.description)
                fields = {col.name for col in q.description}
                expected = {
                    "anesthesia_record": {"anesthesia_method"} if anesthesia else set(),
                    "exam_item_report": {"order_id"} if exam else set(),
                    "labtest_master": {"sample_datetime", "received_datetime"} if lab else set(),
                    HEADER: {
                        "prescription_id",
                        "order_type",
                        "order_status",
                        "record_status",
                        "is_deleted",
                    },
                    ITEM: {
                        "prescription_id",
                        "prescription_item_id",
                        "generic_name",
                        "record_status",
                        "is_deleted",
                    },
                }
                if (
                    columns < {HEADER: 17, ITEM: 21}.get(table, 1)
                    or not expected.get(table, set()) <= fields
                ):
                    result[table] = {"status": "blocked", "reason": "columns"}
                    continue
                q.execute(sql.SQL("SELECT EXISTS(SELECT 1 FROM {})").format(name))
                result[table] = {
                    "status": "readable",
                    "columns": columns,
                    "has_rows": q.fetchone()[0],
                }
        ok = all(r["status"] in ("readable", "excluded", "warning") for r in result.values())
        rx = None
        if all(result[t]["status"] == "readable" for t in (HEADER, ITEM)):
            q.execute("""SELECT count(DISTINCT
                            (h.institute_id,h.patient_id,h.visit_id,h.prescription_id))
                            FILTER (WHERE h.prescription_id IS NOT NULL),
                        count(i.prescription_item_id),
                        count(*) FILTER (WHERE h.prescription_id IS NULL),
                        count(*) FILTER (WHERE i.prescription_item_id IS NULL)
                        FROM cdm.inpat_prescription h FULL JOIN cdm.inpat_prescription_item i
                        USING(institute_id,patient_id,visit_id,prescription_id)""")
            headers, items, orphans, incomplete = q.fetchone()
            rx = {"headers": headers, "items": items, "orphans": orphans, "incomplete": incomplete}
            ok = (
                ok
                and not orphans
                and not incomplete
                and (phase in ("preflight", "before") or headers > 0)
            )
        return {"ok": ok, "tables": result, "rx": rx}


def require_report(root, path):
    digest, tables = scope(root)
    r = json.loads(path.read_bytes())
    policy = policy_for(root)
    if policy:
        if r.get("sha256") != summary(r):
            raise ValueError("reader_digest")
        for key in set(tables) | policy["sources"].keys():
            row = r["tables"][key]
            if key not in policy["sources"]:
                valid = row["status"] == "excluded"
            elif key not in tables and row["status"] == "warning":
                valid = row["reason"] == "table_missing"
            else:
                valid = (
                    row["status"] == "readable"
                    and not row["denied"]
                    and not row["missing"]
                    and (set(policy["sources"][key]["required"]) | NEW.get(key, set())
                         | policy.get("additions", {}).get(key, set()))
                    <= set(row["projection"])
                )
            if not valid:
                raise ValueError("reader_evidence")
        tables = sorted(set(tables) | policy["sources"].keys())
    if not (
        r["ok"] is True
        and r["phase"] == "before"
        and r["reader"] == ROLE
        and r["database"] == DATABASE
        and r["release"] == digest
        and 0 <= time.time() - r["checked"] <= 1800
        and sorted(r["tables"]) == tables
        and (policy or all(v["status"] == "readable" for v in r["tables"].values()))
        and r["rx"]["orphans"] == r["rx"]["incomplete"] == 0
    ):
        raise ValueError("reader_gate")


def main():
    import psycopg2

    p = argparse.ArgumentParser()
    p.add_argument("phase", choices=("preflight", "before", "after"))
    p.add_argument("--release", type=Path, default=Path(__file__).resolve().parents[1])
    p.add_argument("--passfile", type=Path, required=True)
    p.add_argument("--host", required=True)
    p.add_argument("--port", type=int, required=True)
    args = p.parse_args()
    digest, tables = scope(args.release)
    f = args.passfile
    if (
        not f.is_absolute()
        or not f.is_file()
        or f.is_symlink()
        or (os.name == "posix" and (f.stat().st_mode & 0o077 or f.stat().st_uid != os.geteuid()))
    ):
        raise ValueError("reader_passfile")
    for key in list(os.environ):
        if key.startswith("PG"):
            del os.environ[key]
    with closing(
        psycopg2.connect(
            host=args.host,
            port=args.port,
            dbname=DATABASE,
            user=ROLE,
            passfile=str(f),
            connect_timeout=5,
            application_name="medqc_cdm_reader_check",
            options="-c default_transaction_read_only=on -c statement_timeout=30000 "
            "-c lock_timeout=2000",
        )
    ) as conn:
        report = readback(
            conn,
            tables,
            args.phase,
            policy=policy_for(args.release),
            exam=(args.release / "candidate_setup/sf03-exam.sql").is_file(),
            lab=(args.release / "candidate_setup/sf03-lab.sql").is_file(),
            anesthesia=(args.release / "candidate_setup/anesthesia-method.sql").is_file(),
        )
    report.update(
        phase=args.phase, reader=ROLE, database=DATABASE, release=digest, checked=time.time()
    )
    report["sha256"] = summary(report)
    print(json.dumps(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": type(exc).__name__,
                    "reason": str(exc)
                    if type(exc) is ValueError
                    and str(exc)
                    in {
                        "reader_identity_or_schema",
                        "unsafe_reader_role",
                        "reader_policy",
                        "reader_passfile",
                        "checksum",
                        "scope",
                    }
                    else "check_failed",
                    "sqlstate": getattr(exc, "pgcode", None),
                }
            )
        )
        raise SystemExit(1) from None

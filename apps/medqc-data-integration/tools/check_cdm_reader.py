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


def readback(conn, tables, phase, *, anesthesia=False, exam=False, lab=False):
    from psycopg2 import sql

    conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
    with conn.cursor() as q:
        q.execute("""SELECT current_database(), session_user, current_user,
                    current_setting('transaction_read_only'), rolsuper, rolbypassrls,
                    has_schema_privilege('cdm','USAGE'),has_schema_privilege('cdm','CREATE')
                    FROM pg_roles WHERE rolname=current_user""")
        if q.fetchone() != (DATABASE, ROLE, ROLE, "on", False, False, True, False):
            raise ValueError("reader_identity_or_schema")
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
            result[table] = {"status": "readable", "columns": columns, "has_rows": q.fetchone()[0]}
        ok = all(r["status"] == "readable" for r in result.values())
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
            ok = ok and not orphans and not incomplete and (phase == "before" or headers > 0)
        return {"ok": ok, "tables": result, "rx": rx}


def require_report(root, path):
    digest, tables = scope(root)
    r = json.loads(path.read_bytes())
    if not (
        r["ok"] is True
        and r["phase"] == "before"
        and r["reader"] == ROLE
        and r["database"] == DATABASE
        and r["release"] == digest
        and 0 <= time.time() - r["checked"] <= 1800
        and sorted(r["tables"]) == tables
        and all(v["status"] == "readable" for v in r["tables"].values())
        and r["rx"]["orphans"] == r["rx"]["incomplete"] == 0
    ):
        raise ValueError("reader_gate")


def main():
    import psycopg2

    p = argparse.ArgumentParser()
    p.add_argument("phase", choices=("before", "after"))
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
            exam=(args.release / "candidate_setup/sf03-exam.sql").is_file(),
            lab=(args.release / "candidate_setup/sf03-lab.sql").is_file(),
            anesthesia=(args.release / "candidate_setup/anesthesia-method.sql").is_file(),
        )
    report.update(
        phase=args.phase, reader=ROLE, database=DATABASE, release=digest, checked=time.time()
    )
    print(json.dumps(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(
            json.dumps(
                {"ok": False, "error": type(exc).__name__, "sqlstate": getattr(exc, "pgcode", None)}
            )
        )
        raise SystemExit(1) from None

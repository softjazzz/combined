"""仅在 acceptance_r4 创建的合成 PG16 运行。"""

from contextlib import closing
from pathlib import Path
import secrets

import isolated


def check_readers(cfg, db, services):
    original = cfg["clinical"]
    reader = "existing_clinical_reader"
    local = {**cfg, "clinical": dict(original, user=reader)}
    for role in ["cache", "verified_pairs", "evidence"]:
        local.pop(role, None)

    def refuse(expected, **change):
        try:
            isolated.run(
                "check", {**local, "clinical": {**local["clinical"], **change}}
            )
        except ValueError as exc:
            assert str(exc) == expected, str(exc)
            print("reader rejected", expected)
        else:
            raise AssertionError(expected)

    def sql(stmt, args=None):
        with closing(db("synclinical")) as conn, conn, conn.cursor() as cur:
            cur.execute(stmt, args)

    isolated.run("check", cfg)
    refuse("identity")
    refuse("account_clinical", user="")
    refuse("account_clinical", user="ward295_owner")
    key = secrets.token_hex(20)
    sql("CREATE ROLE existing_clinical_reader LOGIN PASSWORD %s", (key,))
    sql("GRANT SELECT ON ALL TABLES IN SCHEMA public TO existing_clinical_reader")
    section = services.split("[ward_clinical]")[1].split("[", 1)[0]
    alt = section.split("user=")[0] + f"user={reader}\npassword={key}\n"
    try:
        Path("services").write_text(services.replace(section, alt))
        isolated.run("check", local)
        with isolated.w.session(local["clinical"], "clinical") as q:
            q.execute(
                "select session_user,current_user,current_setting('transaction_read_only')"
            )
            assert q.fetchone() == (reader, reader, "on")
        for changed in [
            dict(oid=0),
            dict(ip="127.0.0.2"),
            dict(port=0),
            dict(database="wrong"),
        ]:
            refuse("identity", **changed)
        sql("ALTER ROLE existing_clinical_reader SUPERUSER")
        refuse("unsafe_role_clinical")
        # 超级登录角色即使启动时改成已核准的低权角色，也不能通过身份核对。
        sql("ALTER ROLE existing_clinical_reader SET role TO ward295_clinical_ro")
        refuse("identity", user=original["user"])
        sql("ALTER ROLE existing_clinical_reader RESET role")
        sql("ALTER ROLE existing_clinical_reader NOSUPERUSER")
        sql(
            "GRANT UPDATE(record_content) ON daily_course_record TO existing_clinical_reader"
        )
        refuse("source_grants_clinical")
        sql(
            "REVOKE UPDATE(record_content) ON daily_course_record FROM existing_clinical_reader"
        )
        sql("REVOKE SELECT ON daily_course_record FROM existing_clinical_reader")
        refuse("clinical_contract_daily_course_record")
        sql("GRANT SELECT ON daily_course_record TO existing_clinical_reader")
        isolated.run("check", local)
        print(
            "PASS Clinical reader: legacy, existing, identity, endpoint, superuser, column write, missing SELECT"
        )
    finally:
        Path("services").write_text(services)

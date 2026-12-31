"""仅隔离联验。此包装入口不改变固定版本的取材及封存逻辑。"""

import json
import sys
import os
from pathlib import Path

base = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(base / "tools/clinical_roster"),
    str(base / "apps/medqc-data-integration/src"),
]
import ward_service as w  # noqa: E402


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def run(action, cfg):
    require(
        cfg.get("schedule") is False
        and action in ("check", "install", "once", "status"),
        "mode",
    )
    require(
        set(cfg.get("diagnosis_tables", [])) == {w.adm.DX, w.adm.TCM},
        "diagnosis_tables",
    )
    require(cfg["target"]["database"] == w.DB, "target")
    require(action in ("check", "status") or cfg.get("enabled") is True, "disabled")
    cfg = {"cache_enabled": False, **cfg}
    # 预期登录名来自受保护的配置，不从连接结果反填。
    reader = cfg["clinical"].get("user")
    require(
        isinstance(reader, str)
        and bool(reader.strip())
        and reader == reader.strip()
        and reader
        not in {
            "REPLACE_ME",
            "REPLACE_CLINICAL_READER",
            "ward295_owner",
            "ward295_cache_ro",
            "ward_evidence_ro",
        },
        "account_clinical",
    )
    for role, user in [
        ("target", "ward295_owner"),
        ("clinical", reader),
        ("cache", "ward295_cache_ro"),
    ]:
        if role == "cache" and not w.links(cfg):
            continue
        spec = cfg[role]
        require(
            spec["user"] == user and spec["service"] == "ward_" + role,
            "account_" + role,
        )
        if action == "status" and role != "target":
            continue
        with w.session(spec, role) as q:
            q.execute("""SELECT NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls
                OR EXISTS(SELECT FROM pg_auth_members WHERE member=r.oid)) FROM pg_roles r WHERE rolname=current_user""")
            require(q.fetchone() == (True,), "unsafe_role_" + role)
            if role == "target":
                q.execute(
                    "SELECT pg_get_userbyid(datdba)=current_user FROM pg_database WHERE datname=current_database()"
                )
                require(q.fetchone() == (True,), "owner")
                if action == "install":
                    q.execute("""SELECT count(*) FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname NOT IN ('information_schema','public')
                        OR nspname='public' AND EXISTS(SELECT FROM pg_class WHERE relnamespace=pg_namespace.oid)""")
                    require(q.fetchone()[0] == 0, "nonempty")
                if action == "status":
                    q.execute(
                        "SELECT max(observed),(SELECT max(cutoff) FROM ward.frozen) FROM ward.cycles"
                    )
                    print(q.fetchone())
                    return
            else:
                allowed = (
                    [
                        "public." + t
                        for t in cfg["clinical_tables"] + cfg["diagnosis_tables"]
                    ]
                    if role == "clinical"
                    else ["cache_raw.source_record"]
                )
                q.execute(
                    """SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                    WHERE n.nspname !~ '^pg_' AND n.nspname<>'information_schema' AND c.relkind IN ('r','p','v','m','f')
                    AND (has_table_privilege(c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER,REFERENCES')
                    OR has_any_column_privilege(c.oid,'INSERT,UPDATE,REFERENCES')
                    OR (has_any_column_privilege(c.oid,'SELECT') AND NOT (n.nspname||'.'||c.relname=ANY(%s))))""",
                    (allowed,),
                )
                require(q.fetchone()[0] == 0, "source_grants_" + role)
    result = w.preflight(cfg)
    if action == "install":
        w.install(cfg)
        print("installed")
    elif action == "once":
        print(w.cycle(cfg))
    else:
        print(result)


if __name__ == "__main__":
    try:
        path = Path(sys.argv[2])
        require(
            path.stat().st_uid == os.geteuid() and path.stat().st_mode & 0o077 == 0,
            "private_config",
        )
        run(sys.argv[1], json.loads(path.read_text(encoding="utf8")))
    except Exception as exc:
        print(
            "STOP",
            type(exc).__name__,
            str(exc)
            if type(exc) is ValueError
            and str(exc).isascii()
            and str(exc).replace("_", "").isalnum()
            else getattr(exc, "pgcode", None),
            file=sys.stderr,
        )
        sys.exit(1)

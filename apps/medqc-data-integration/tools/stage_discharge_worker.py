"""从已批准的计划和策略生成仅连接 55432 的一次性 worker 配置。"""

import argparse
import json
import os
from pathlib import Path

from medqc_ingest.control.runtime import ControlRuntime
from medqc_ingest.discharge_recover import TARGET


def build(worker, bindings, directory, passfile, clinical_user):
    def db(name, user):
        return {
            "host": "127.0.0.1",
            "port": 55432,
            "database": name,
            "user": user,
            "passfile": str(passfile),
        }

    pilot = bindings["profiles"]["clinical_primary_pilot"]
    if not (
        pilot["enabled"]
        and bindings["daily_dual"]["four_documents"]
        and bindings["daily_dual_reverse"]
        and bindings["periop_dual_reverse"]
    ):
        raise ValueError("source_configuration")
    endpoints = {role: db(TARGET[role], "medqc_sync") for role in ("ingest", "cdm")}
    policy = dict(bindings["daily_dual"]["visit_index"], target="isolated")
    new_bindings = {
        "profiles": {
            "clinical_primary_pilot": {
                "enabled": True,
                "plan_file": pilot["plan_file"],
                "plan_sha256": pilot["plan_sha256"],
                "row_cap": pilot.get("row_cap", 299),
                **endpoints,
                "clinical_source": db(
                    "medqc_sync_control_acceptance_20991101000018", clinical_user
                ),
            }
        },
        "daily_dual_reverse": True,
        "periop_dual_reverse": True,
        "daily_dual": {
            "four_documents": True,
            "visit_index": policy,
            "discharge_roster": True,
            "state_directory": str(directory / "state"),
        },
    }
    new_worker = {
        "postgres": db(TARGET["control"], "medqc_job_worker"),
        "catalog": worker.get("catalog", {}),
        "profile_approvals": worker.get("profile_approvals", {}),
        "worker": {
            "worker_id": "iso-discharge-1203",
            "bindings_file": str(directory / "bindings.json"),
        },
    }
    return new_worker, new_bindings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--isolation-passfile", type=Path, required=True)
    parser.add_argument("--clinical-user", required=True)
    a = parser.parse_args()
    os.umask(0o077)
    worker = json.loads(a.template.read_bytes())
    bindings = json.loads(Path(worker["worker"]["bindings_file"]).read_bytes())
    root = a.output.resolve()
    cfg, bound = build(
        worker, bindings, root, a.isolation_passfile.resolve(strict=True), a.clinical_user
    )
    root.mkdir(mode=0o700, exist_ok=False)
    (root / "state").mkdir(mode=0o700)
    for name, doc in (("bindings.json", bound), ("worker.json", cfg)):
        with (root / name).open("x", encoding="utf-8", newline="\n") as out:
            json.dump(doc, out, ensure_ascii=False, indent=2)
    staged = ControlRuntime.load(root / "worker.json")
    staged.load_bindings()
    print(json.dumps({"validated": True, "port": 55432, "config": str(root / "worker.json")}))


if __name__ == "__main__":
    main()

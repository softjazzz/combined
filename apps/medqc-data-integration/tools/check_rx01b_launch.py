"""切换前验证服务入口、依赖和配置。只读本地文件，不启动服务、不连数据库。"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

ENTRY = "tools/run_sync_control.py"
ENTRY_SHA = "ed6d8f2764f9f4169696b989e7538863c26f531f0bb82b5ed27664a83ff47005"
PATCH = "f5f6274002978a9d10b983f41c1b13114c519eb6"


def require(ok, stage):
    if not ok:
        raise ValueError(stage)


def verify(root, role):
    manifest = json.loads((root / "MANIFEST.json").read_bytes())
    legacy = manifest.get("package_revision") == "RX01b" and manifest["commit"] == PATCH
    require(legacy or manifest["cdm_reader_gate"]["required"] is True, "release")
    require(
        hashlib.sha256((root / ENTRY).read_bytes()).hexdigest()
        == (ENTRY_SHA if legacy else manifest["service_entry_sha256"]),
        "entry",
    )
    for line in (root / "CHECKSUMS.txt").read_text().splitlines():
        digest, name = line.split("  ", 1)
        require(hashlib.sha256((root / name).read_bytes()).hexdigest() == digest, "checksum")
    subprocess.run(
        [
            sys.executable,
            "-B",
            str(root / ENTRY),
            "--config",
            f"/etc/medqc-sync/{role}.json",
            role,
            "--help",
        ],
        cwd=root,
        stdout=subprocess.DEVNULL,
        check=True,
        timeout=20,
    )
    sys.path.insert(0, str(root / "src"))
    import psycopg2

    import medqc_ingest.clinical_rx as rx
    import medqc_ingest.control.bootstrap as bootstrap

    for module in (bootstrap, rx):
        require(Path(module.__file__).resolve().is_relative_to(root / "src"), "module_origin")
    if role == "api":
        import uvicorn

        from medqc_ingest.control.api import create_app

        require(callable(create_app) and callable(uvicorn.run), "api_import")
    require(callable(psycopg2.connect), "driver")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("release", type=Path)
    p.add_argument("role", choices=("api", "worker"))
    p.add_argument("--config", type=Path)
    p.add_argument("--staged", type=Path)
    p.add_argument("--day")
    p.add_argument("--reader-report", type=Path)
    a = p.parse_args()
    verify(a.release.resolve(strict=True), a.role)
    if a.config:
        from medqc_ingest.control.profiles import ProfileCatalog
        from medqc_ingest.control.runtime import ControlRuntime

        runtime = ControlRuntime.load(a.config, role=a.role)
        ProfileCatalog(runtime.catalog_metadata)
        if a.role == "api":
            from medqc_ingest.control.auth import TokenAuth

            TokenAuth.from_file(runtime.api.tokens_file)
        else:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from check_cdm_reader import require_report

            require(a.reader_report, "reader_report_required")
            require_report(a.release, a.reader_report)
            require(a.staged and a.day, "staged")
            old = json.loads(runtime.worker.bindings_file.read_bytes())
            new = json.loads(a.staged.read_bytes())
            option = new["daily_dual"].pop("discharge_prescriptions")
            previous = old["daily_dual"].pop("discharge_prescriptions", None)
            require(
                old == new
                and option["from_day"] == a.day
                and (previous is None or previous == option),
                "config_delta",
            )
            staged = replace(runtime, worker=replace(runtime.worker, bindings_file=a.staged))
            f = staged.load_bindings()["daily_dual"]
            require(
                f.rx_source_user == "medqc_rx_reader"
                and f.rx_from_day.isoformat() == a.day
                and f.visit_index.target == "formal"
                and f.senior_approval_ref
                and f.late_four_from_day
                and f.rx_approval_ref,
                "rx_policy",
            )
            secret = f.rx_password_file
            require(
                not secret.is_symlink()
                and secret.stat().st_uid == os.geteuid()
                and not secret.stat().st_mode & 0o077
                and os.access(secret, os.R_OK),
                "passfile",
            )
    print(
        json.dumps(
            {
                "role": a.role,
                "entry": "ok",
                "config_checked": bool(a.config),
                "reader_checked": a.role == "worker" and bool(a.config),
            }
        )
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(
            json.dumps(
                {
                    "status": "blocked",
                    "error": type(e).__name__,
                    "location": getattr(e, "location", None),
                }
            )
        )
        raise SystemExit(1) from None

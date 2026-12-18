"""从固定 Git 树确定性打包，不读取现场配置或历史档案。"""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import zipfile

import check_cdm_reader as gate

ROOT = Path(__file__).resolve().parents[1]
TOOLS = """run_sync_control full_cache_schedule stage_discharge_roster stage_discharge_worker
r6_readback check_rx01b_launch check_cdm_reader sf02_plan94 sf02_readonly upgrade_final""".split()


def sha(b):
    return hashlib.sha256(b).hexdigest()


def pack(path, files):
    with zipfile.ZipFile(path, "x") as z:
        for name in sorted(files):
            z.writestr(zipfile.ZipInfo(name), files[name], compress_type=zipfile.ZIP_DEFLATED)
    print(sha(path.read_bytes()), path.name)


def build(folder):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT)

    rev = git("rev-parse", "HEAD").decode().strip()
    paths = git("ls-tree", "-r", "--name-only", rev, ".").decode().splitlines()
    names = [
        p
        for p in paths
        if p.startswith(
            ("src/", "contracts/", "control_migrations/", "migrations/", "target_migrations/")
        )
        or p in ("pyproject.toml", "requirements-sync-control.lock")
    ]
    names += ["tools/" + t + ".py" for t in TOOLS]
    names += [
        "candidate_setup/" + n + ".sql"
        for n in ("sf03-exam", "sf03-lab", "anesthesia-method", "clinical-rx")
    ]
    import io

    with zipfile.ZipFile(io.BytesIO(git("archive", "--format=zip", rev, "."))) as tree:
        files = {p: tree.read(p) for p in names}
        tests = {
            p: tree.read(p)
            for p in paths
            if p.startswith(("tests/test_", "candidate_setup/")) and p not in files
        }
    if len([n for n in files if n.startswith("contracts/")]) != 14:
        raise ValueError("contracts")
    manifest = dict(
        commit=rev,
        package_revision="SYNC-UPGRADE-FINAL-01",
        production_enabled=False,
        serial_enabled=False,
        history_enabled=False,
        service_entry_sha256=sha(files["tools/run_sync_control.py"]),
        cdm_reader_gate=dict(
            required=True, reader=gate.ROLE, tool=gate.TOOL, tables=gate.required_tables(files)
        ),
    )
    files["MANIFEST.json"] = json.dumps(manifest, sort_keys=True, indent=2).encode()
    files["CHECKSUMS.txt"] = "".join(f"{sha(files[p])}  {p}\n" for p in sorted(files)).encode()
    folder.mkdir(parents=True, exist_ok=True)
    pack(folder / "runtime.zip", files)
    pack(folder / "synthetic.zip", tests)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    build(parser.parse_args().output)

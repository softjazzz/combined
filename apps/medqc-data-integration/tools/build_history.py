"""从固定 Git 提交生成独立的隔离复验包，不修改日常升级产物。"""

import argparse
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import build_upgrade_final as base


def unpack(path):
    with ZipFile(path) as z:
        return {p: z.read(p) for p in z.namelist()}


def build(out):
    with TemporaryDirectory() as d:
        base.build(Path(d))
        files = unpack(Path(d) / "runtime.zip")
        tests = unpack(Path(d) / "synthetic.zip")
    manifest = json.loads(files["MANIFEST.json"])
    manifest.update(package_revision="SYNC-HISTORY-RECOVERY-01-DEV", isolated_only=True)
    files["MANIFEST.json"] = json.dumps(manifest, sort_keys=True, indent=2).encode()
    del files["CHECKSUMS.txt"]
    for tool in (
        "history_recovery",
        "history_surgery",
        "history_matrix",
        "history_preview",
        "history_documents",
    ):
        path = f"tools/{tool}.py"
        files[path] = subprocess.check_output(
            ["git", "show", manifest["commit"] + ":./" + path], cwd=base.ROOT
        )
    ddl = "candidate_setup/history-audit.sql"
    files[ddl] = tests.pop(ddl)
    files["CHECKSUMS.txt"] = "".join(f"{base.sha(files[p])}  {p}\n" for p in sorted(files)).encode()
    out.mkdir(parents=True, exist_ok=True)
    base.pack(out / "history.zip", files)
    base.pack(out / "tests.zip", tests)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    build(parser.parse_args().output)

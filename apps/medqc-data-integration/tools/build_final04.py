"""在固定库 apps/medqc-data-integration 下运行，输出路径由第一个参数指定。"""

import ast
import hashlib
import io
import json
import subprocess
import sys
import zipfile
from pathlib import Path

out = Path(sys.argv[1])
out.mkdir(exist_ok=True)
base = "abd771ce857e6de6c9da8a539a4f30bc8f166aad"
old = "f5f6274002978a9d10b983f41c1b13114c519eb6"


def git(*args):
    return subprocess.check_output(["git", *args])


rev = git("rev-parse", "HEAD").decode().strip()
git("merge-base", "--is-ancestor", base, rev)
tree = git("show", "-s", "--format=%T", rev).decode().strip()

with zipfile.ZipFile(io.BytesIO(git("archive", "--format=zip", rev, "."))) as z:
    paths = [n for n in z.namelist() if not n.endswith("/")]
    src = {p: z.read(p) for p in paths}


def sha(b):
    return hashlib.sha256(b).hexdigest()


def pack(n, files):
    with zipfile.ZipFile(out / n, "x") as f:
        for k, v in sorted(files.items()):
            f.writestr(zipfile.ZipInfo(k), v, compress_type=zipfile.ZIP_DEFLATED)
    print(n, len(files), sha((out / n).read_bytes()))


g = {"__name__": "gate"}
exec(src["tools/check_cdm_reader.py"], g)

tools = next(
    ast.literal_eval(x.value.func.value).split()
    for x in ast.parse(src["tools/build_upgrade_final.py"]).body
    if isinstance(x, ast.Assign) and getattr(x.targets[0], "id", "") == "TOOLS"
)
files = {
    p: v
    for p, v in src.items()
    if p.startswith(
        ("src/", "contracts/", "control_migrations/", "migrations/", "target_migrations/")
    )
    or p in ("pyproject.toml", "requirements-sync-control.lock")
}
for t in tools:
    p = "tools/" + t + ".py"
    files[p] = src[p]
for t in ("sf03-exam", "sf03-lab", "anesthesia-method", "clinical-rx"):
    p = "candidate_setup/" + t + ".sql"
    files[p] = src[p]
for t in ("recovery", "surgery", "matrix", "preview", "documents"):
    p = "tools/history_" + t + ".py"
    files["history/" + p] = src[p]
p = "candidate_setup/history-audit.sql"
files["history/" + p] = src[p]
assert len([p for p in files if p.startswith("contracts/")]) == 14
assert len(json.loads(files["contracts/accepted-manual-contract.json"])["interfaces"]) == 40
assert not any(
    "sf04" in p.lower() or "history" in p and not p.startswith("history/") for p in files
)
files[g["POLICY"]] = src[g["POLICY"]]
manifest = {
    "commit": rev,
    "tree": tree,
    "baseline": old,
    "package_revision": "SYNC-UPGRADE-FINAL-04",
    "isolated_document_policy": False,
    "automatic_binding": False,
    "production_authorized": False,
    "historical_recovery_authorized": False,
    "production_enabled": False,
    "serial_enabled": False,
    "history_enabled": False,
    "bootstrap_enabled": False,
    "projection_revision": "discharge-time-v1+exam-order-v1+lab-times-v1+anesthesia-method-v1",
    "delivery_revision": "discharge-time-v1:delivery-1",
    "service_entry_sha256": sha(files["tools/run_sync_control.py"]),
    "cdm_reader_gate": {
        "policy_sha256": sha(files[g["POLICY"]]),
        "required": True,
        "reader": g["ROLE"],
        "tool": g["TOOL"],
        "tables": g["required_tables"](files),
    },
}
files["MANIFEST.json"] = json.dumps(manifest, indent=2, sort_keys=True).encode()
files["CHECKSUMS.txt"] = "".join(f"{sha(files[n])}  {n}\n" for n in sorted(files)).encode()
pack("FINAL04-runtime.zip", files)
pack(
    "tests.zip",
    {
        p: v
        for p, v in src.items()
        if p.startswith(("tests/test_", "candidate_setup/"))
        and p not in files
        and "history/" + p not in files
    },
)
(out / "MANIFEST.json").write_bytes(files["MANIFEST.json"])
(out / "runtime-files.tsv").write_bytes(
    ("path\tsha256\n" + "".join(f"{p}\t{sha(v)}\n" for p, v in sorted(files.items()))).encode()
)
(out / "RX01b-source-diff.tsv").write_bytes(
    git("diff", "--name-status", "--relative", old, rev, "--", ".")
)

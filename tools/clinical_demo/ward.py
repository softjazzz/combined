"""离线演示库。仅向新建的私有目录生成 SQLite，绝不打开现有库写入。"""

import argparse
import hashlib
import json
import sqlite3
import stat
import uuid
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from cases import synthetic, at

# 历史适配层只接受已审核脱敏的逐版本快照；字段白名单取自标准样本。
FIELDS = defaultdict(set)
for example in synthetic():
    for event in example["events"]:
        FIELDS[event["table"]].update(event["data"])


def require(ok):
    if not ok:
        raise ValueError("演示数据、时间、身份或目标不符合合同")


def clock(value):
    require(datetime.strptime(value, "%Y-%m-%dT%H:%M:%S").isoformat() == value)
    return value


LINKS = {
    "labtest_item_report": ("labtest_master", "test_id"),
    "exam_item_report": ("exam_master", "exam_id"),
    "pathology_exam_report": ("pathology_exam_master", "pathology_id"),
}


def select_events(case, cutoff, historical):
    versions = {}
    uncertain = set()
    omitted = 0
    for e in case["events"]:
        table, doc, data = e["table"], e["document_id"], e["data"]
        require(
            table in FIELDS and set(data) <= FIELDS[table] and doc.startswith("DEMO_")
        )
        require(all(isinstance(v, str) for v in data.values()))
        if historical:
            require(e["identity"] == case["identity"])
            if (
                e.get("audit") != "immutable_deidentified_version"
                or e.get("state") != "active"
            ):
                uncertain.add((table, doc))
                omitted += 1
                continue
        required = {"record_datetime", "available_at"}
        if "record_content" in FIELDS[table]:
            required.update(("record_content", "submit_datetime"))
        if "report_time" in FIELDS[table]:
            required.add("report_time")
        if table.startswith("inpat_"):
            required.update(("order_id", "prescribed_datetime"))
        if not all(data.get(k) for k in required):
            uncertain.add((table, doc))
            omitted += 1
            continue
        require(
            all(
                data.get(k, "DEMO_").startswith("DEMO_")
                for k in data
                if k.endswith("_id")
            )
        )
        known = max(
            clock(v)
            for k, v in data.items()
            if k.endswith(("_time", "_datetime", "_at"))
        )
        require(case["admission"] <= data["record_datetime"])
        if table == "discharge_record":
            require(data["discharge_datetime"] == case["discharge"])
            known = max(known, case["discharge"])
        if known > cutoff:
            continue
        key = table, doc
        if key in versions:
            previous, old = versions[key]
            require(previous != known or old == data)
            if previous > known:
                continue
        versions[key] = known, data
    return {k: v for k, v in versions.items() if k not in uncertain}, omitted


def build(source=None, cutoff=None):
    hist = source is not None
    if hist:
        require(
            source["contract"] == "demo_redacted_v1" and source["deidentified"] is True
        )
        require(clock(cutoff) <= clock(source["verified_through"]))
    mode = "historical" if hist else "standard"
    start, end = (cutoff, cutoff) if cutoff else (at(1, 0), at(7, 18))
    require(hist or cutoff is None)
    ward = dict(
        ward_id="demo_" + mode,
        ward_name="演示综合病区",
        department="综合病区",
        default_demo_clock=cutoff or at(3, 8),
        min_demo_clock=start,
        max_demo_clock=end,
        cases=[],
    )
    manifest = dict(
        contract_version="clinical_demo_pack_v1",
        source_mode=mode,
        pack_id="demo-" + mode + "-" + end.replace(":", ""),
        pack_name="综合病区模拟数据",
        deidentified=True,
        wards=[ward],
    )
    tables = defaultdict(list)
    seen, beds = set(), set()
    omitted = 0
    for case in source["cases"] if hist else synthetic():
        i = case["number"]
        require(type(i) is int and 1 <= i <= 999 and i not in seen)
        seen.add(i)
        prefix = "DEMO_HIST_" if hist else "DEMO_STD_"
        tri = dict(
            institute_id=prefix + "HOSP",
            patient_id=prefix + f"P{i:03}",
            visit_id=prefix + f"V{i:03}",
        )
        adm, dis = clock(case["admission"]), clock(case["discharge"])
        require(adm < dis)
        if hist:
            require(
                case["identity"] == tri
                and case["evidence"] == "verified_admit_discharge_pair"
            )
            require(case["admit_identity"] == tri == case["discharge_identity"])
            require(
                case["admission_known_at"] and clock(case["admission_known_at"]) >= adm
            )
            if not adm <= cutoff < dis or case["admission_known_at"] > cutoff:
                continue
        bed = f"{i:02}床"
        require(bed not in beds)
        beds.add(bed)
        ward["cases"].append(
            dict(
                **tri,
                bed_no=bed,
                department=ward["department"],
                anchor_admission_time=adm,
                anchor_discharge_time=None if hist else dis,
            )
        )
        reg = dict(
            **tri,
            name=f"演示患者{i:02}",
            admission_datetime=adm,
            admission_dept_name=ward["department"],
            ward_name=ward["ward_name"],
            bed_no=bed,
            patient_status="在院" if hist else "出院",
            discharge_datetime=None if hist else dis,
        )
        tables["inpat_registration"].append(reg)
        versions, skipped = select_events(case, end, hist)
        omitted += skipped
        orders = {}
        requests = {}
        for (t, _), (time, v) in versions.items():
            if t.startswith("inpat_"):
                require(v["order_id"] not in orders)
                orders[v["order_id"]] = time
            for master, field in LINKS.values():
                if t == master:
                    link = (master, v[field])
                    require(link not in requests)
                    requests[link] = (time, v["order_id"])
        for (table, doc), (known, data) in versions.items():
            if "order_id" in data:
                require(
                    data["order_id"] in orders and orders[data["order_id"]] <= known
                )
            if table in LINKS:
                master, field = LINKS[table]
                request = requests.get((master, data[field]))
                require(
                    request and request[0] <= known and request[1] == data["order_id"]
                )
            row = dict(**tri, document_id=doc, **data)
            row["available_at"] = known
            if table == "admission_record":
                row.update(
                    bed_no=bed, dept_name=ward["department"], admission_datetime=adm
                )
            tables[table].append(row)
    require(1 <= len(beds) <= 30)
    manifest["pack_id"] += (
        "-"
        + hashlib.sha256(json.dumps(tables, sort_keys=True).encode()).hexdigest()[:16]
    )
    return manifest, dict(tables), omitted


def fixture():
    cases = list(synthetic())
    for case in cases:
        i = case["number"]
        key = dict(
            institute_id="DEMO_HIST_HOSP",
            patient_id=f"DEMO_HIST_P{i:03}",
            visit_id=f"DEMO_HIST_V{i:03}",
        )
        case.update(
            admission_known_at=case["admission"],
            identity=key,
            admit_identity=key,
            discharge_identity=key,
            evidence="verified_admit_discharge_pair",
        )
        for event in case["events"]:
            event.update(
                identity=key, state="active", audit="immutable_deidentified_version"
            )
    return dict(
        contract="demo_redacted_v1",
        deidentified=True,
        verified_through=at(7, 18),
        cases=cases,
    )


def digest(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


def safe(path):
    require(
        not path.is_symlink()
        and not getattr(path.lstat(), "st_file_attributes", 0)
        & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def verify(path):
    safe(path)
    require(
        path.is_dir()
        and {p.name for p in path.iterdir()}
        == {"manifest.json", "demo_cdm.sqlite", "demo.sha256"}
    )
    for p in path.iterdir():
        safe(p)
        require(p.is_file() and p.stat().st_nlink == 1)
    require(path.joinpath("demo.sha256").read_text() == seal(path))
    meta = json.loads(path.joinpath("manifest.json").read_bytes())
    require(
        meta["contract_version"] == "clinical_demo_pack_v1"
        and meta["deidentified"] is True
    )
    require(
        meta["source_mode"] in ("standard", "historical")
        and path.name == "demo_" + meta["source_mode"]
    )
    expected = (
        "DEMO_HIST_HOSP" if meta["source_mode"] == "historical" else "DEMO_STD_HOSP"
    )
    keys = ("institute_id", "patient_id", "visit_id")
    cases = [tuple(c[k] for k in keys) for w in meta["wards"] for c in w["cases"]]
    require(
        cases and len(set(cases)) == len(cases) and all(k[0] == expected for k in cases)
    )
    conn = sqlite3.connect(
        (path / "demo_cdm.sqlite").as_uri() + "?mode=ro&immutable=1", uri=True
    )
    try:
        require(conn.execute("PRAGMA integrity_check").fetchone() == ("ok",))
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        require(
            "inpat_registration" in tables
            and tables <= set(FIELDS) | {"inpat_registration"}
        )
        for t in tables:
            found = set(
                conn.execute(
                    f'SELECT DISTINCT institute_id,patient_id,visit_id FROM "{t}"'
                )
            )
            require(
                found == set(cases)
                if t == "inpat_registration"
                else found <= set(cases)
            )
    finally:
        conn.close()
    return meta


def seal(path):
    return "demo-v1 " + " ".join(
        digest(path / f) for f in ("manifest.json", "demo_cdm.sqlite")
    )


def manage(root, action, mode, bundle=None):
    path = root / ("demo_" + mode)
    require(mode in ("standard", "historical"))
    for parent in (root, *root.parents):
        safe(parent)
    if action == "check":
        return verify(path)["pack_id"]
    if action in ("reset", "uninstall") or path.exists():
        old = verify(path)
        if action == "uninstall":
            # 只摘除本工具生成的同名包，不递归清理用户目录。
            path.rename(root / (path.name + ".offline-" + uuid.uuid4().hex))
            return "offline"
        if action == "init":
            require(old == bundle[0])
            require(read(path) == clean(bundle[1]))
            return "unchanged"
    require(action in ("init", "reset"))
    meta, tables, skipped = bundle
    require(meta["source_mode"] == mode)
    require(
        tables["inpat_registration"]
        and all(
            r["institute_id"]
            == ("DEMO_HIST_HOSP" if mode == "historical" else "DEMO_STD_HOSP")
            for rows in tables.values()
            for r in rows
        )
    )
    stage = root / (path.name + ".building-" + uuid.uuid4().hex)
    stage.mkdir(mode=0o700)
    db = stage / "demo_cdm.sqlite"
    conn = sqlite3.connect(":memory:")
    try:
        for table, rows in tables.items():
            cols = sorted(set().union(*(r.keys() for r in rows)))
            require(table.isidentifier() and all(k.isidentifier() for k in cols))
            conn.execute(
                f'CREATE TABLE "{table}" ('
                + ",".join(f'"{k}" TEXT' for k in cols)
                + (
                    ", PRIMARY KEY(institute_id,patient_id,visit_id))"
                    if table == "inpat_registration"
                    else ", PRIMARY KEY(institute_id,patient_id,visit_id,document_id))"
                )
            )
            conn.executemany(
                f'INSERT INTO "{table}" VALUES (' + ",".join("?" for _ in cols) + ")",
                [[row.get(k) for k in cols] for row in rows],
            )
        conn.commit()
        require(conn.execute("PRAGMA integrity_check").fetchone() == ("ok",))
        # Python 3.10 无 serialize，使用 SQLite 自身的独占新文件导出。
        require(not db.exists() and not db.is_symlink())
        conn.execute("VACUUM INTO ?", (str(db),))
    finally:
        conn.close()
    (stage / "manifest.json").write_bytes(
        json.dumps(meta, ensure_ascii=False, indent=2).encode()
    )
    (stage / "demo.sha256").write_bytes(seal(stage).encode())
    require(not path.is_symlink())
    if action == "reset":
        require(verify(path) == old)
        manage(root, "uninstall", mode)
    stage.rename(path)
    verify(path)
    return dict(
        pack=meta["pack_id"],
        excluded=skipped,
        rows={k: len(v) for k, v in tables.items()},
    )


def clean(tables):
    return {
        t: [{k: v for k, v in r.items() if v is not None} for r in rows]
        for t, rows in tables.items()
    }


def read(path):
    verify(path)
    conn = sqlite3.connect(
        (path / "demo_cdm.sqlite").as_uri() + "?mode=ro&immutable=1", uri=True
    )
    try:
        conn.row_factory = sqlite3.Row
        return {
            t: [
                {k: r[k] for k in r.keys() if r[k] is not None}
                for r in conn.execute(f'SELECT * FROM "{t}"')
            ]
            for t in [*FIELDS, "inpat_registration"]
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (t,)
            ).fetchone()
        }
    finally:
        conn.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["init", "check", "reset", "uninstall", "sample"])
    p.add_argument("--mode", choices=["standard", "historical"], default="standard")
    p.add_argument("--at")
    p.add_argument("--source", type=Path)
    p.add_argument("--offline-demo", required=True, action="store_true")
    args = p.parse_args()
    if args.action == "sample":
        print(json.dumps(fixture(), ensure_ascii=True))
        raise SystemExit
    bundle = None
    if args.action in ("init", "reset"):
        if args.mode == "historical":
            bundle = build(
                json.loads(args.source.read_bytes()) if args.source else fixture(),
                args.at,
            )
        else:
            require(not args.source and not args.at)
            bundle = build()
    print(manage(Path.cwd(), args.action, args.mode, bundle))

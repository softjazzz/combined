"""只读核对已结束的四类任务。只输出按类型聚合的统计，不输出成员键。"""

import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from uuid import UUID


def inspect(path):
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        counts = Counter()
        expected = {}
        for key, state, payload in db.execute(
            "SELECT unit_key,state,payload FROM units WHERE phase='publish'"
        ):
            entry = json.loads(payload)
            expected[key] = entry["pin"]
            counts["publish_" + state] += 1
        seen = {}
        by_kind = {}
        for kind, key, pin, action, reason in db.execute(
            "SELECT kind,source_key_hash,pin,action,reason FROM document_outcome"
        ):
            seen[kind + ":" + key] = pin
            by_kind.setdefault(kind, Counter())[action + "/" + (reason or "none")] += 1
        captures = db.execute("SELECT state,result FROM units WHERE phase='capture'").fetchall()
        observed = sum(
            json.loads(raw)["observed"] for state, raw in captures if state == "succeeded"
        )
        incomplete = db.execute(
            "SELECT count(*) FROM units WHERE state IN ('running','pending','failed')"
        ).fetchone()[0]
        return {
            "accounted": not incomplete and expected == seen and len(expected) == observed,
            "observed": observed,
            "classified": len(seen),
            "incomplete_units": incomplete,
            "binding_review": db.execute(
                "SELECT count(*) FROM units WHERE phase='binding_review'"
            ).fetchone()[0],
            "publish": counts,
            "outcomes": by_kind,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("state_directory", type=Path)
    parser.add_argument("job_id", type=UUID)
    args = parser.parse_args()
    report = inspect(args.state_directory / f"daily-{args.job_id}.sqlite3")
    print(json.dumps(report, sort_keys=True))
    raise SystemExit(0 if report["accounted"] else 1)

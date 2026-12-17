"""基于已核对的 bindings 原件生成候选副本。不会操作数据库或 worker。"""

import argparse
import hashlib
import json
import os
from datetime import date
from pathlib import Path


def unique_keys(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate_binding_key")
    return value


def stage(source, expected_sha256, output, *, isolated=False, from_day=None):
    raw = source.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("input_sha256")
    doc = json.loads(raw, object_pairs_hook=unique_keys)
    policy = doc["daily_dual"]
    if (
        policy.get("four_documents") is not True
        or not policy.get("visit_index", {}).get("approval_ref")
        or (
            isolated
            and (
                policy.get("visit_index", {}).get("target") != "isolated"
                or "senior_directory_time" in policy
            )
        )
        or (not isolated and not policy.get("senior_directory_time", {}).get("approval_ref"))
        or doc.get("daily_dual_reverse") is not True
        or doc.get("periop_dual_reverse") is not True
        or type(policy.get("discharge_roster", False)) is not bool
    ):
        raise ValueError("existing_followup_configuration")
    if from_day is not None:
        index = policy["visit_index"]
        if (
            date.fromisoformat(from_day).isoformat() != from_day
            or index.get("target") != ("isolated" if isolated else "formal")
            or date.fromisoformat(from_day) < date.fromisoformat(index["first_discharge_day"])
            or policy.get("scan_from_day", from_day) != from_day
        ):
            raise ValueError("daily_rollout_boundary")
        policy["scan_from_day"] = from_day
    policy["discharge_roster"] = True
    data = (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode()
    with os.fdopen(os.open(output, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600), "wb") as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    return hashlib.sha256(data).hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bindings", type=Path, required=True)
    parser.add_argument("--expect-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--isolated", action="store_true")
    parser.add_argument("--from-day", help="固定常态上线首个出院日，YYYY-MM-DD")
    args = parser.parse_args()
    try:
        digest = stage(
            args.bindings,
            args.expect_sha256,
            args.output,
            isolated=args.isolated,
            from_day=args.from_day,
        )
    except (KeyError, TypeError, AttributeError, ValueError, OSError) as exc:
        parser.exit(1, f"生成配置副本失败 ({type(exc).__name__})\n")
    print(json.dumps({"staged": True, "sha256": digest}))

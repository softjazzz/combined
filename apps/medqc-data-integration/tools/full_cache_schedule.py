"""由已锁定的 Caché 合同生成计划或离线验收控制 API 返回的计划、作业。"""

import argparse
import json
from collections import Counter
from datetime import date
from pathlib import Path

from medqc_ingest.control.accepted import PROFILE
from medqc_ingest.control.cache_day_proof import approved_cache_interfaces
from medqc_ingest.control.cache_day_scope import partial_units
from medqc_ingest.control.models import ControlError


def canonical_day(value):
    try:
        day = date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError("day must be YYYY-MM-DD") from None
    if day.isoformat() != value or day < date(1900, 1, 1):
        raise ValueError("day must be YYYY-MM-DD")
    return value


def schedule_config(initial_partial_day=None):
    names = sorted(approved_cache_interfaces())
    config = {
        "frequency": "daily",
        "local_time": "02:30",
        "timezone": "Asia/Shanghai",
        "window_days": 1,
        "request": {
            "profile": PROFILE,
            "interfaces": names,
            "mode": "replay",
            "publish": True,
            "plan_version": 2,
        },
    }
    if initial_partial_day is not None:
        config["initial_partial_day"] = canonical_day(initial_partial_day)
    return config


def check_request(actual, expected):
    for key, value in expected.items():
        if key == "interfaces":
            names = Counter(actual[key])
            approved = Counter(value)
            if names != approved:
                raise ValueError(
                    f"interfaces missing={list((approved - names).elements())} "
                    f"extra={list((names - approved).elements())}"
                )
        elif type(actual.get(key)) is not type(value) or actual[key] != value:
            raise ValueError(key)
    if actual.keys() != expected.keys():
        raise ValueError("request_fields")


def check_schedule(saved, day=None):
    config = saved["config"]
    if "initial_partial_day" in config:
        actual_day = canonical_day(config["initial_partial_day"])
    else:
        actual_day = None
    expected = schedule_config(day if day is not None else actual_day)
    check_request(config["request"], expected.pop("request"))
    check_request({k: v for k, v in config.items() if k != "request"}, expected)


def check_job(job, day):
    canonical_day(day)
    req = schedule_config()["request"]
    expected_request = dict(req, start_date=day, end_date=day)
    actual_request = job["request"]
    if job.get("source") != "schedule" or job.get("status") != "succeeded":
        raise ValueError("job_source_or_status")
    if "reused_cache" in actual_request:
        try:
            units = partial_units(actual_request)
        except ControlError as error:
            raise ValueError(error.location) from None
        expected_request["reused_cache"] = actual_request["reused_cache"]
        expected = Counter((unit["interface_name"], unit["phase"]) for unit in units)
    else:
        expected = Counter(
            (name, phase) for name in req["interfaces"] for phase in ("extract", "publish")
        )
    check_request(actual_request, expected_request)
    actual = Counter()
    for unit in job["units"]:
        if unit["source_date"] != day or unit["status"] != "succeeded":
            raise ValueError("unit_date_or_status")
        actual[unit["interface_name"], unit["phase"]] += 1
    if actual != expected:
        raise ValueError(
            f"unit_scope missing={list((expected - actual).elements())} "
            f"extra={list((actual - expected).elements())}"
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("plan")
    commands.add_parser("partial-plan").add_argument("--day", required=True, type=canonical_day)
    plan = commands.add_parser("check-plan")
    plan.add_argument("file", type=Path)
    plan.add_argument("--day", type=canonical_day, help="核对已保存的首个补缺日期")
    job = commands.add_parser("check-job")
    job.add_argument("file", type=Path)
    job.add_argument("--day", required=True, type=canonical_day)
    args = parser.parse_args()
    if args.command in {"plan", "partial-plan"}:
        print(json.dumps(schedule_config(getattr(args, "day", None)), indent=2))
        return
    data = json.loads(args.file.read_bytes())
    if args.command == "check-plan":
        check_schedule(data, args.day)
    else:
        check_job(data, args.day)
    print(json.dumps({"ok": True, "check": args.command, "interfaces": 40}))


if __name__ == "__main__":
    main()

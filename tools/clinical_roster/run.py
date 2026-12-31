"""离线处理合成 NDJSON，每行一个增量批次，向标准输出写出独立快照。"""

import argparse
import json
import sys
from contextlib import closing

from replay import Stream, at, sample, time


def run(batches):
    previous = None
    stream = Stream()
    with closing(stream.db):
        for batch in batches:
            cutoff = batch["as_of"]
            if previous and time(cutoff) <= time(previous):
                raise ValueError("clock_order")
            if previous and any(
                e.get("seen") and time(e["seen"]) <= time(previous)
                for e in batch["events"]
            ):
                # 不接受回填伪造的接收时间，正常重投应携带这次观察时间。
                raise ValueError("retroactive_observation")
            stream.append(batch["events"])
            snapshot = stream.snapshot(cutoff)
            yield dict(
                snapshot=snapshot,
                unreplayable_inputs=stream.unreplayable,
                changed=len(stream.changes(previous, cutoff))
                if previous
                else len(snapshot["rows"]),
            )
            previous = cutoff


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--synthetic-only", required=True, action="store_true")
    parser.add_argument("--stdin", action="store_true")
    args = parser.parse_args()
    batches = (
        (json.loads(line) for line in sys.stdin)
        if args.stdin
        else [
            {
                "as_of": at(h),
                "events": [
                    e
                    for e in sample()
                    if (h == 0 or time(e["seen"]) > time(at(h - 1)))
                    and time(e["seen"]) <= time(at(h))
                ],
            }
            for h in range(5)
        ]
    )
    for result in run(batches):
        print(json.dumps(result, ensure_ascii=False))

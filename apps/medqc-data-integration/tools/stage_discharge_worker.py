"""已退役的历史隔离入口，仅保留参数说明。"""

import argparse
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--isolation-passfile", type=Path, required=True)
    parser.add_argument("--clinical-user", required=True)
    parser.parse_args()
    parser.error("一次性隔离验收已退役，禁止推断目标库或生成配置")


if __name__ == "__main__":
    main()

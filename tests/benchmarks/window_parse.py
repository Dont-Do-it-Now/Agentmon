"""Paired synthetic measurements of the exact pure local window-parser source."""
import argparse
import ast
from dataclasses import dataclass
from datetime import datetime, timezone
import math
from pathlib import Path
import time


def load(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    chosen = [node for node in tree.body if
              isinstance(node, (ast.FunctionDef, ast.ClassDef)) and
              node.name in {"Window", "parse_ts", "window"}]
    module = ast.Module(body=chosen, type_ignores=[])
    scope = {"dataclass": dataclass, "datetime": datetime, "timezone": timezone}
    exec(compile(module, str(path), "exec"), scope)
    return scope["window"]


def quantiles(values):
    ordered = sorted(values)
    return [round(ordered[math.ceil(len(ordered) * p) - 1], 6) for p in (.5, .95, .99)]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("before", type=Path)
    parser.add_argument("--pairs",type=int,default=100)
    args = parser.parse_args()
    if not 1 <= args.pairs <= 200:
        parser.error("pairs must be 1–200")
    after = Path(__file__).resolve().parents[2] / "agents/base.py"
    readers = [load(args.before), load(after)]
    for name, fixture in (("numeric", {"p":42.25,"r":1700000000}),
                          ("text", {"p":"42.25","r":"2026-01-01T09:00:00+09:00"}),
                          ("missing", {"p":None,"r":None})):
        expected = readers[0](fixture,"p","r")
        samples = [[], []]
        for i in range(args.pairs + 10):
            for side in (i % 2, 1 - i % 2):
                start = time.perf_counter_ns()
                for _ in range(10000):
                    result = readers[side](fixture,"p","r")
                elapsed = (time.perf_counter_ns() - start) / 1e6
                assert (result.used_percent,result.resets_at) == (expected.used_percent,expected.resets_at)
                if i >= 10:
                    samples[side].append(elapsed)
        print(name,"P50/P95/P99 ms",[quantiles(v) for v in samples])


if __name__ == "__main__":
    main()

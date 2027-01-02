"""Paired benchmark of exact local state-reader source using only in-memory fixtures."""
import argparse
import ast
import io
import json
import math
from pathlib import Path
import time


def load(source: Path, payload: str):
    tree = ast.parse(source.read_text(encoding="utf-8"))
    selected = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                and node.name in {"_state_timestamp", "_load_state"}]
    module = ast.Module(body=selected, type_ignores=[])
    scope = {"json": json, "math": math, "time": time, "STATE_PATH": "synthetic",
             "open": lambda *_a, **_k: io.StringIO(payload)}
    exec(compile(module, str(source), "exec"), scope)
    return scope["_load_state"]


def quantiles(samples):
    values = sorted(samples)
    return [round(values[math.ceil(len(values) * p) - 1], 6) for p in (.5, .95, .99)]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("before", type=Path)
    parser.add_argument("--pairs", type=int, default=100)
    args = parser.parse_args()
    if not 1 <= args.pairs <= 200:
        parser.error("pairs must be 1–200")
    after = Path(__file__).resolve().parents[2] / "dashboard.py"
    for size in (100, 10000):
        acks = {f"synthetic-{n}": n + .25 for n in range(size)}
        payload = json.dumps({"baseline": 0.0, "acks": acks})
        readers = [load(args.before, payload), load(after, payload)]
        samples = [[], []]
        for index in range(args.pairs + 10):
            for side in (index % 2, 1 - index % 2):
                start = time.perf_counter_ns()
                actual = readers[side]()
                elapsed = (time.perf_counter_ns() - start) / 1e6
                assert actual == (acks, 0.0)
                if index >= 10:
                    samples[side].append(elapsed)
        print(size, "P50/P95/P99 ms", [quantiles(v) for v in samples])


if __name__ == "__main__":
    main()

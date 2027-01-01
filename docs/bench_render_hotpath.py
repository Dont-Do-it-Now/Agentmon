"""Synthetic offline benchmark: prior dashboard.py + d200.py vs current render."""
import argparse
import importlib.util
import math
import random
import statistics
import sys
import time
from pathlib import Path
from unittest.mock import patch

# Run from repository root, or resolve the same root from this script.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dashboard
import d200
from agents import AgentSession, MODULES


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def measure(fn, repeat):
    start = time.perf_counter_ns()
    for _ in range(repeat):
        fn()
    return (time.perf_counter_ns() - start) / repeat / 1e6


def quantiles(values):
    values = sorted(values)
    return [statistics.median(values), *[values[math.ceil(p * len(values)) - 1] for p in (0.95, 0.99)]]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("old_dir", type=Path, help="directory containing prior dashboard.py and d200.py")
    parser.add_argument("--font", required=True)
    parser.add_argument("--bold-font", required=True)
    parser.add_argument("--pairs", type=int, default=100)
    args = parser.parse_args()
    old_dashboard = load("old_dashboard", args.old_dir / "dashboard.py")
    old_d200 = load("old_d200", args.old_dir / "d200.py")
    # Only local image rendering. No D200 construction, USB or real data.
    for module in (d200, old_d200):
        module.FONT_PATH, module.BOLD_PATH = args.font, args.bold_font
    fixture = [AgentSession(MODULES[i % len(MODULES)].KEY, str(i), "Example project", 100.0,
                           state=("running", "done", "needs_input")[i % 3],
                           title=("Short", "A relatively long synthetic title with multiple words",
                                  "Long Korean 한글 제목 fixture " * 2)[i % 3],
                           model="Sample", branch="feature", context=0.65,
                           seen=i == 1) for i in range(9)]
    def tile_batch(module):
        return [module._session_button(s, blink) for blink in (True, False) for s in fixture]
    # Compare all fields, then byte-for-byte rendered PNG output for both blink phases.
    # Freeze the seen-session age string for deterministic results.
    with patch("agents.base.time.time", return_value=200.0):
        old_tiles, new_tiles = tile_batch(old_dashboard), tile_batch(dashboard)
        assert old_tiles == new_tiles
        for a, b in zip(old_tiles, new_tiles):
            assert old_d200.render_icon(a) == d200.render_icon(b)
        jobs = [
            ("tile data, 18 tiles", lambda: tile_batch(old_dashboard), lambda: tile_batch(dashboard), 100),
            ("PNG render, 18 tiles", lambda: [old_d200.render_icon(b) for b in old_tiles],
             lambda: [d200.render_icon(b) for b in new_tiles], 1),
        ]
        rng = random.Random(4182)
        for name, before, after, repeat in jobs:
            for _ in range(8):
                before()
                after()
            samples = [[], []]
            for _ in range(args.pairs):
                order = [0, 1]
                rng.shuffle(order)
                for i in order:
                    samples[i].append(measure((before, after)[i], repeat))
            print(name, [list(map(lambda x: round(x, 3), quantiles(series))) for series in samples])


if __name__ == "__main__":
    main()

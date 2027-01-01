"""Offline paired benchmark for watch-index queries, not the Windows watcher."""
import importlib.util
import math
import os
from pathlib import Path
import random
import statistics
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agents import watch as after


def load_baseline(path):
    spec = importlib.util.spec_from_file_location("agents.watch_before", path)
    before = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = before
    spec.loader.exec_module(before)
    return before


def benchmark(before, fresh, cutoff):
    pattern = os.path.join(os.path.abspath("synthetic"), "**", "*.jsonl")
    managers = []
    for module in (before, after):
        manager = module.FileWatchManager()
        manager.register = lambda _pattern: None
        manager._rescan_if_due = lambda: None
        for i in range(10_000):
            root = "synthetic" if i % 2 else "other"
            path = os.path.abspath(f"{root}/group{i % 31}/log{i}.jsonl")
            manager._files[path] = module._File(path, 1, 2_000_000_000 if i < fresh else 0)
        managers.append(manager)

    expected = managers[0].files(pattern, cutoff)
    assert expected == managers[1].files(pattern, cutoff)
    for _ in range(12):
        for manager in managers:
            manager.files(pattern, cutoff)
    values = [[], []]
    rng = random.Random(7)
    for _ in range(100):
        order = [0, 1]
        rng.shuffle(order)
        for i in order:
            started = time.perf_counter_ns()
            result = managers[i].files(pattern, cutoff)
            elapsed = time.perf_counter_ns() - started
            assert result == expected
            values[i].append(elapsed / 1e6)

    def stats(samples):
        ranked = sorted(samples)
        return [round(value, 3) for value in (
            statistics.median(samples),
            ranked[math.ceil(len(ranked) * .95) - 1],
            ranked[math.ceil(len(ranked) * .99) - 1],
        )]

    print({"fresh": fresh, "cutoff": cutoff, "count": len(expected),
           "baseline_ms": stats(values[0]), "fixed_ms": stats(values[1])})


if __name__ == "__main__":
    baseline = load_baseline(sys.argv[1])
    benchmark(baseline, 1000, 1)
    benchmark(baseline, 10000, 1)
    benchmark(baseline, 10000, None)

"""Compare exact watch.py versions using only temporary synthetic log records."""
import importlib.util
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from agents import claude
from agents.watch import FileWatchManager, METRICS


def previous_manager(path):
    spec = importlib.util.spec_from_file_location("agents.watch_before", path / "agents/watch.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.FileWatchManager


def summary(samples):
    data = sorted(samples)
    return [round(statistics.median(data), 4),
            round(data[(95 * len(data) + 99) // 100 - 1], 4),
            round(data[(99 * len(data) + 99) // 100 - 1], 4)]


def run(before, pairs):
    parsers = (previous_manager(before), FileWatchManager)
    with tempfile.TemporaryDirectory() as tmp:
        fixture = Path(tmp) / "synthetic.jsonl"
        for every in (10, 1):
            records = []
            for i in range(10000):
                if i % every:
                    records.append({"type": "user", "message": {"content": "synthetic prompt"}})
                else:
                    records.append({"type": "assistant", "timestamp": "2024-01-01T00:00:00Z",
                                    "sessionId": "synthetic", "requestId": str(i),
                                    "message": {"id": str(i), "model": "synthetic",
                                                "usage": {"input_tokens": 10, "output_tokens": 5}}})
            fixture.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
            expected = [row for line in fixture.read_text().splitlines()
                        for row in claude._parse_log_line(line)]
            results = [[], []]
            for i in range(pairs + 4):
                for side in (range(2) if i % 2 else (1, 0)):
                    manager = parsers[side]()
                    old_count = METRICS.snapshot()["counts"].get("jsonl_lines", 0)
                    start = time.perf_counter_ns()
                    value = manager.read_jsonl(str(fixture), claude._parse_log_line, key="synthetic")
                    elapsed = (time.perf_counter_ns() - start) / 1e6
                    assert value == expected
                    assert METRICS.snapshot()["counts"]["jsonl_lines"] - old_count == len(records)
                    if i >= 4:
                        results[side].append(elapsed)
            print(json.dumps({"fixture_bytes": fixture.stat().st_size, "records": len(records),
                              "usage_records": len(expected), "pairs": pairs,
                              "before_ms_p50_p95_p99": summary(results[0]),
                              "after_ms_p50_p95_p99": summary(results[1])}), flush=True)


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        raise SystemExit("usage: jsonl_metrics.py BEFORE_CHECKOUT [PAIRS]")
    pairs = int(sys.argv[2]) if len(sys.argv) == 3 else 100
    if not 1 <= pairs <= 200:
        raise SystemExit("pairs must be between 1 and 200")
    run(Path(sys.argv[1]).resolve(), pairs)

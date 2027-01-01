"""Offline tail budget fixture. Only disposable synthetic text is read."""
import argparse
import importlib.util
import math
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agents.watch import FileWatchManager


def load_old(path):
    spec = importlib.util.spec_from_file_location("agents.watch_before", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.FileWatchManager


def quantiles(values):
    values = sorted(values)
    return [statistics.median(values), *[values[math.ceil(len(values)*p)-1] for p in (.95,.99)]]


def main():
    args = argparse.ArgumentParser()
    args.add_argument("before", type=Path)
    args = args.parse_args()
    managers = [load_old(args.before), FileWatchManager]
    append = b"x" * (1024 * 1024) + b"\nnew title\n"
    original_open = open
    rng = random.Random(1845)
    samples, bytes_read = [[], []], [[], []]
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder, "fixture.txt")
        for pair in range(104):
            order = [0, 1]; rng.shuffle(order)
            for side in order:
                path.write_bytes(b"old title\n")
                manager = managers[side]()
                counts = []
                class Reader:
                    def __init__(self, stream): self.stream = stream
                    def __enter__(self): return self
                    def __exit__(self, *_): self.stream.close()
                    def seek(self, position): return self.stream.seek(position)
                    def read(self, *args):
                        data = self.stream.read(*args); counts.append(len(data)); return data
                def append_before_open(name, mode):
                    with original_open(name, "ab") as stream:
                        stream.write(append)
                    return Reader(original_open(name, mode))
                start = time.perf_counter_ns()
                with patch("builtins.open", side_effect=append_before_open):
                    first = manager.read_tail_cached(str(path), lambda lines: lines[-1], size=16)
                second = manager.read_tail_cached(str(path), lambda lines: lines[-1], size=16)
                elapsed = (time.perf_counter_ns()-start)/1e6
                assert first == ("new title" if side == 0 else "old title")
                assert second == "new title"
                if pair >= 4:
                    samples[side].append(elapsed)
                    bytes_read[side].append(counts[0])
    print("first read bytes before/after:", [sorted(set(v)) for v in bytes_read])
    print("paired P50/P95/P99 ms:", [quantiles(v) for v in samples])


if __name__ == "__main__":
    main()

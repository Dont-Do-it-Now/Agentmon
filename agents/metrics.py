"""대시보드 성능 측정용 저비용 카운터."""

from __future__ import annotations

import threading
import time
from collections import defaultdict
from contextlib import contextmanager


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts = defaultdict(int)
        self._time = defaultdict(lambda: [0, 0.0, 0.0])

    def add(self, name: str, value: int = 1) -> None:
        with self._lock:
            self._counts[name] += value

    @contextmanager
    def measure(self, name: str):
        started = time.perf_counter()
        try:
            yield
        finally:
            elapsed = time.perf_counter() - started
            with self._lock:
                item = self._time[name]
                item[0] += 1
                item[1] += elapsed
                item[2] = max(item[2], elapsed)

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "counts": dict(self._counts),
                "timings": {
                    k: {"count": v[0], "total_ms": round(v[1] * 1000, 2),
                        "max_ms": round(v[2] * 1000, 2)}
                    for k, v in self._time.items()
                },
            }


METRICS = Metrics()

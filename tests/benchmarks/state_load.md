# Local persisted dashboard-state loading

A single malformed state timestamp previously discarded all valid local
completion markers and the existing baseline; non-finite values were
accepted and a very large integer caused an uncaught OverflowError. The
reader now accepts finite nonnegative numbers and older numeric strings,
keeps valid fields independently, uses the existing initialization-time
fallback only for an invalid baseline, and closes the file on every path.
This is local display-state parsing only. The ack/save/focus/session
actions are unchanged.

Reproduce the exact state-reader function benchmark against parent
d54944d using an in-memory JSON fixture (no real state files):

```sh
git show d54944d:dashboard.py > /tmp/agentmon-before-dashboard.py
python -B tests/benchmarks/state_load.py /tmp/agentmon-before-dashboard.py
```

100 alternating sample pairs after 10 warmup pairs. Exact returned maps
and baseline compared on every sample. P50/P95/P99 ms:

| Valid markers | Before | After |
| --- | --- | --- |
| 100 | 0.026840/0.049874/0.115106 | 0.030847/0.082144/0.109155 |
| 10,000 | 4.312720/6.418459/7.694821 | 4.731297/6.557012/8.396727 |

An initial per-marker helper produced 10k median 5.329 → 8.083 ms, so
the common persisted-float path was optimized to avoid helper dispatch
and conversion while still rejecting NaN/infinity. The remaining
~0.42 ms median overhead at 10,000 markers is a one-time load validation
cost, not a claimed speed improvement. No disk/desktop idle measurement.
58/58 synthetic tests pass, including independent valid markers, missing
or invalid baseline, overflow, and deterministic stream closing; the
previous ResourceWarning no longer occurs in the suite.

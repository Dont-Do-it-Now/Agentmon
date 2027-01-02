# Pure local quota-window metadata validation

The shared parser previously accepted NaN, infinity, out-of-range percentages,
and booleans as measurements; malformed numeric resets or usage strings could
throw, and offset-free date strings would later fail subtraction from an aware
UTC clock. It now validates each field independently, preserves valid numeric
strings/aware reset timestamps, and leaves the malformed measurement unknown
instead of inventing a value or discarding the other field. No provider API,
account, session, control or network is used by the fixture.

Reproduce the actual pure function benchmark against review parent a69553a:

```sh
git show a69553a:agents/base.py > /tmp/agentmon-before-base.py
python -B tests/benchmarks/window_parse.py /tmp/agentmon-before-base.py
```

100 alternating pairs after 10 warmup pairs, 10,000 calls per sample, exact
valid percentage and reset timestamp parity on every sample. P50/P95/P99 ms:

| Synthetic input | Before | After |
| --- | --- | --- |
| Numeric percentage/reset | 11.574624/16.317263/19.645561 | 13.348729/21.162615/23.241872 |
| Numeric string/aware ISO reset | 13.644513/15.807071/22.500552 | 16.148346/19.458521/26.460184 |
| Both missing | 7.293509/10.982223/15.233550 | 5.031791/6.210098/14.838651 |

The initial validation version incurred more common-case overhead, so the
final implementation avoids percentage conversions for already-float values,
returns immediately for missing fields, and recognizes ISO offsets without
an additional timezone calculation. The remaining median validation cost
is roughly 0.18–0.25 microseconds/call for known values; no speed claim for
known-value inputs or real desktop idle resources.

Two regression fixtures exposed eight wrong-value assertions and seven
exceptions before the fix. Final full offline suite 60/60 passes.

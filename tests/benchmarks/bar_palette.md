# Offline usage panel palette cache

Parent 95fe9768 (audit/herdr-cache-safety review branch). Usage bars
reconverted the same foreground and track hex strings and recomputed
the same tint on every draw. Cache the exact tint by both colors, bounded
to 128 entries; ratio and geometry remain dynamic and unchanged.

Red regression: 20 stable empty-bar draws called int() 120 times.
After: 6 conversions, 19 subsequent cache hits. Actual Pillow bytes
match the preexisting drawing formula for 24 ratio/color combinations
(including zero, negative, fractional and >100% ratios); 256 unique
palettes cannot retain more than 128 entries.

Run `python -B tests/benchmarks/bar_palette.py /path/to/95fe9768-checkout --font /path/to/local.ttf`.
100 alternating paired samples, 10 warmups, Python/Pillow on the same
Linux host, actual synthetic RGB drawing / exact PNG bytes with a local
DejaVuSans fixture font and no reset clocks.

Wall P50/P95/P99 ms:
- 1,000 bars, three stable palettes:
  37.356/49.154/82.918 -> 32.148/40.030/56.011 (14% lower median).
- 1,000 bars, 256 rotating palettes exceeding cache capacity:
  37.815/49.014/62.978 -> 38.252/51.130/69.114.
  The pathological churn case costs about 1.2% median due to eviction.
- Six complete three-row PNG panels:
  40.489/58.405/189.851 -> 40.288/54.647/84.772.
  Complete rendering median is essentially unchanged; noisy tails do
  not establish a whole-panel acceleration.

CPU P50 likewise 37.058 -> 32.154, 37.820 -> 38.258,
40.494 -> 40.220 ms. The cache is bounded; total heap and idle CPU
were not measured. Full synthetic regression suite 62/62.
No physical display, device, provider, actual session or startup was
involved.

# File watcher event index validation

Recursive watcher events used to index unrelated regular files and directories,
and accumulate generation markers for every removed or added path. At the
periodic file limit, unrelated recent files could evict an older valid session.
Only matching regular files now enter the index; generation markers are
needed only for JSONL readers and are removed when their cache is pruned.
Matching uses the same normalized fnmatch rule as file retrieval.

Validation (Python 3.12.16, Linux, disposable directory, no real credentials,
Native Windows watcher startup mocked; actual event handling and file I/O):
five of six new regression checks failed before; all six plus seven existing
contract checks pass after. The unchanged-size/mtime replacement regression
passes both before and after.

Synthetic workload: 2,000 existing .txt files, one .jsonl, register *.jsonl,
then feed each .txt add event through the actual _apply entry point. 100
alternating paired runs (fresh manager each time); timing excludes registration.
Time P50/P95/P99: 8.996/19.560/23.964 ms before, 6.228/12.301/13.670 ms after.
A separate tracemalloc run retained 496,587 vs 27,715 bytes, peak
497,399 vs 131,930; index entries 2,001 vs 1, generation entries 2,000 vs 0.
Timing depends on concurrent machine load (one preliminary 50-pair run
had a worse P99), so these are fixture measurements, not real OS CPU results
or a universal speedup. Real Windows watcher and D200 hardware not tested.

## Parsed-content retention

A reduced-cap fixture (three indexed JSONL files, capacity two) demonstrated
that maintenance does not enforce the nominal 4,096 active-content cache
threshold. A strict stable-admission cap and an LRU variant were evaluated
but rejected: 160 files x 50 synthetic records with actual Codex and Claude
parsers, capacity 128, 40 alternating ordered scans had P50/P95/P99
0.982/1.438/1.608 ms unbounded, 9.202/12.648/17.568 ms stable admission,
42.385/54.739/64.981 ms LRU. Reparsed lines were 0/64,000/320,000, respectively.
Stable admission cut traced current memory 3,373,334 to 2,960,566 bytes
but the slowdown was not acceptable. No hard active-working-set cap is claimed.

Instead, usage readers declare their existing eight-day modification-time
lookback. Maintenance removes their parsed results only once the indexed file
ages outside that window, or a missing indexed JSONL is confirmed deleted.
The file index remains intact and a file that becomes recent again is reparsed.
Unrelated tail readers retain their existing behavior.

Validation: new deleted-file and expired-usage regressions failed before,
all 15 unittest cases pass after. Linux Python 3.12.16, synthetic temporary
files only; actual Codex/Claude parsers, 160 files x 50 records, warm cache,
128 aged to nine days, normal rescan, then 100 alternating ordered scans.
Identical active output and zero reparses for both versions. Retained entries
160 to 32; separate tracemalloc run current 3,296,942 to 1,006,606 bytes
(69.5% lower), peak 3,377,595 to 3,387,299 bytes. P50/P95/P99
0.399/0.581/0.785 to 0.382/0.662/0.803 ms; no general speedup claimed.
One traced rescan increased 6.135 to 15.736 ms; additional work occurs at
five-minute maintenance, not on each read. Native Windows watcher, D200,
actual application idle CPU/RSS and a workload exceeding the active cache
threshold remain unverified.

## Repeated index queries

Recent usage queries now reject expired entries before pattern matching.
For common glob patterns, the compiled regex is resolved once per query,
rather than retrieving it from the cache for every file. The existing
separator/case normalization and bracket-class fallback are unchanged.

Reproduce against the previous revision (run from the repository root):

```sh
git show e4e4e40791fe8c22508b8d82833aa4f2690f44bb:agents/watch.py > /tmp/watch-before.py
python docs/bench_watch_query.py /tmp/watch-before.py
```

Linux Python 3.12.16, 10,000 synthetic index entries, half matching the
recursive glob; 12 warmups and 100 paired randomized-order samples per
scenario. Registration/rescan are stubbed and actual query paths are
executed; every returned list matches the baseline. Latency in milliseconds
(P50/P95/P99, nearest rank for tails):

| Fixture | Before | After |
| --- | --- | --- |
| 10% recent, cutoff | 6.974 / 9.254 / 11.594 | 1.004 / 2.037 / 3.672 |
| 100% recent, cutoff | 7.538 / 9.636 / 26.355 | 5.765 / 6.721 / 10.019 |
| No cutoff | 7.122 / 9.085 / 11.637 | 4.786 / 6.470 / 8.083 |

The 90%-expired fixture has 90% fewer candidate regex matches;
the explicit common-pattern check verifies one regex lookup per query.
Timing depends on shared machine load, and the result is not a measurement
of application idle CPU, real Windows watcher, hardware, or real session data.

## Offline tile rendering

The session title renderer always displayed at least 24pt, but the font-fit
loop previously measured 22pt through 14pt before discarding those results.
It now stops at the display minimum. Other font-fit callers keep their
historical behavior. Palette mixing also uses a bounded 128-entry cache of
color strings (no session text), avoiding repeated RGB conversion for the
same static colors.

Run against the prior revision from the repository root:

```sh
mkdir -p /tmp/agentmon-render-before
git show 12f4e99e980f3cd95895c9910c4c4c6efecc546e:dashboard.py > /tmp/agentmon-render-before/dashboard.py
git show 12f4e99e980f3cd95895c9910c4c4c6efecc546e:d200.py > /tmp/agentmon-render-before/d200.py
python docs/bench_render_hotpath.py /tmp/agentmon-render-before \
  --font /usr/share/fonts/truetype/dejavu/DejaVuSans.ttf \
  --bold-font /usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf
```

Linux Python 3.12.16, Pillow 13.0.0, fixed synthetic nine-session page in
both blink phases (18 tiles), including long and short text. Actual tile
data fields and all rendered PNG bytes were identical. Eight warmups and
100 paired randomized-order samples, milliseconds per 18 tiles
(P50/P95/P99, nearest-rank tails):

| Fixture | Before | After |
| --- | --- | --- |
| Session tile data | 0.252 / 0.386 / 0.496 | 0.080 / 0.140 / 0.311 |
| PNG rendering | 82.219 / 114.817 / 161.693 | 76.933 / 103.085 / 110.784 |

New regression tests failed before and all 43 unit tests pass after.
This is an offline fixture with the same Linux font files on both builds,
not a measurement of Windows rendering, hardware throughput, process-wide
idle CPU or memory. No hardware or live session was accessed.

## Concurrent append and bounded tail snapshots

The title reader used the file size from stat to choose a tail offset, but
then read to the current EOF. A concurrent writer could append a much larger
batch, causing the cache to read beyond its declared window and associate
the newer title with the older file marker. The reader now limits its read
to the observed tail length; the next call detects changed metadata and
refreshes the result. It still does not lock the writer.

```sh
git show bb2c48500a7c1c3033a7feed60e92a0faab2d162:agents/watch.py > /tmp/watch-before.py
python docs/bench_tail_budget.py /tmp/watch-before.py
```

Linux Python 3.12.16, actual tail reader and disposable text fixture, 1MiB
append after stat and before open, configured tail budget 16 bytes. Four
warmup pairs and 100 seeded randomized-order measured pairs. First read
previously consumed 1,048,597 bytes, and now consumes 10 bytes (the observed
file length); the next read returns the new title in both versions. The
first result is intentionally corrected from premature new title to the old
snapshot's title. The two-read workload including the same synthetic append
and mock overhead measured P50/P95/P99 1.644 / 1.995 / 2.383 ms before,
0.358 / 0.610 / 1.548 ms after. Regression failed before; all 46 unit tests
pass after. No actual application logs, hardware, idle memory or CPU measured.

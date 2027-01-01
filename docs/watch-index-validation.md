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

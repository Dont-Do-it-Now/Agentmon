# Offline cache snapshot generation safety

Parent d875fd63 (audit/herdr-cache-safety review branch). The read-only
JSONL/tail cache previously statted a path and then opened it. Replacing
the file between these operations could read new bytes at an old offset
and publish mixed-generation records with the old identity. A short
read after truncation could publish a new marker without a complete
snapshot.

Validate the observed byte count and opened descriptor identity/size/time
before parsing or publishing. A changed JSONL snapshot retains its last
complete cached records and marker; an inconsistent tail returns unknown.
The next read re-evaluates the path. Ordinary same-descriptor appends
still read only the originally observed byte budget. Equal-length edits
detected by changed mtime are rejected. This is optimistic metadata
validation, not an atomic snapshot or proof against an in-place writer
that changes and restores metadata or rewrites while growing.

In the same tail cache path, avoid constructing a new unused state and
thread lock on every cache hit; under the existing lock, create it only
on a miss. Actual red 20 allocations -> 1, repeated identical values.

Actual synthetic red tests: a stat/open replacement yielded old id1 plus
new id4, a replaced tail returned text under the old marker, and a short
read published an incorrect mtime marker. All corrected; same-inode
same-size edit and existing append-budget/concurrency behavior verified.
Full synthetic suite 67/67.

Run `python -B tests/benchmarks/snapshot_identity.py /path/to/d875fd63-checkout --pairs 100`
under an isolated home. 100 alternating pairs, ten warmups, actual source
readers, one disposable 10k-line JSONL fixture, exact valid outputs.

Wall P50/P95/P99 ms:
- 2,000 tail hits: 13.565/16.238/23.930 -> 11.578/15.168/17.168.
- 100 forced cold tail reads: 2.619/4.237/6.587 -> 2.652/4.638/7.031.
- 2,000 ordinary JSONL hits: 12.117/14.697/18.331 -> 11.979/13.716/15.351.
- One cold 10k-line JSONL read: 26.627/34.479/137.644 -> 26.663/77.401/106.053.

CPU P50 13.569 -> 11.583, 2.622 -> 2.655, 12.122 -> 11.985,
26.635 -> 26.657 ms respectively. Cold read now has one descriptor
stat for validation; median near parity, tails vary and no cold-speed
claim. Only tail-hit median is lower. Linux synthetic filesystem test;
Windows native watcher/runtime, real sessions, devices, provider and
idle CPU were not exercised.

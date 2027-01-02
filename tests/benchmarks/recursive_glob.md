# Bounded recursive bracket-glob matching

Parent bb94c28 (audit/herdr-cache-safety review branch). The component
fallback used by bracket classes and trailing recursive glob components
could revisit equivalent path/pattern states many times when several
recursive wildcards matched the same directory components. A pure
14-component nonmatching synthetic path triggered 6,947 fnmatch
calls; very deep recursive patterns could also exceed the call stack.

Retain the ordinary greedy matching path, with a 128-attempt budget
only for patterns with multiple recursive components. On exhausted
budget, restart using an explicit stack, visiting each path/pattern
state once. More than 128 recursive components directly take that
iterative path. Common compiled patterns and single-recursive matching
semantics are unchanged. The fallback's working set is per-call,
bounded by path-component x pattern-component states, not a new
persistent cache. This concerns the component fallback only, not the
regular-expression engine used by ordinary compiled patterns.

Actual synthetic red dispatch count 6,947 -> 271 after the bounded
greedy prefix plus unique-state fallback. 1,000 deterministic random
path/patterns match the independent recursive reference; hidden,
zero-depth and trailing recursive component behavior is preserved.
A 1,200-recursive-component synthetic bracket pattern matches without
recursion overflow. Full suite 71/71, no real file discovery.

Run `python -B tests/benchmarks/recursive_glob.py /path/to/bb94c28-checkout --pairs 100`.
Pure path strings, same Python host, exact output parity, 100 alternating
pairs after eight warmups. Initial always-iterative and memoized
prototypes were discarded after an ordinary multi-bracket regression
of about 25–29%; final adaptive path reduces that overhead.

Repeated wall P50/P95/P99 ms:
- 1,000 common compiled matches: 1.523/1.709/1.778 ->
  1.547/1.762/1.789.
- 1,000 single-recursive bracket matches: 9.082/10.754/12.169 ->
  9.453/11.017/11.224.
- 1,000 multi-recursive bracket matches: 9.267/14.722/24.414 ->
  9.836/18.224/29.464.
- Ten pathological no-match calls: 57.362/85.121/131.976 ->
  2.806/5.217/7.311 (20.4x median).
- 100 late successful matches: 2.528/5.851/17.915 ->
  2.587/5.568/8.948.

CPU P50 1.526 -> 1.551, 9.088 -> 9.462, 9.235 -> 9.843,
57.352 -> 2.811, 2.533 -> 2.591 ms. The prior final run reproduced
pathological 79.677 -> 3.729 ms; ordinary multi-bracket overhead
about 0.57–0.76 ms per 1,000 paths, and single-bracket about
0.37–0.43 ms. This is a deliberate bounded worst-case tradeoff,
not a general speed claim. No native watcher, device, provider,
actual session, filesystem scan or idle CPU was measured.

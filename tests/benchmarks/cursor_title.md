# Offline Cursor prompt title extraction

Parent a013366f (audit/herdr-cache-safety review branch).

A latest user prompt starting with a blank line was skipped, displaying
an older prompt instead. Indentation could consume the 48-character
title window. Decoder recursion errors could also escape the title
reader, and the unnamed tail cache key could share a different reader's
interpretation of the same local file.

Select the first meaningful line, trim leading/trailing whitespace,
preserve timestamp-marker filtering, and cap the visible text at
48 characters. Small prompts use a bounded splitline path; long pasted
text searches only for the first visible character and a line break
within the visible prefix, without allocating a list of all lines.
Skip malformed decoder nesting and scope the tail cache to the named
Cursor title reader.

Actual red latest-blank/timestamp tests failed against the parent,
and an injected synthetic decoder recursion error escaped the baseline
but the candidate retained the previous valid title. Additional fixture
checks named-reader isolation and 1,000 randomized Unicode/title cases
against the independent splitlines reference; full synthetic regression
suite 76/76. Only local title parser was invoked, with an inert synthetic
tail-reader boundary; no actual account or session files.

Run `python -B tests/benchmarks/cursor_title.py /path/to/a013366f-checkout --pairs 100`.
100 alternating paired samples after eight warmups, actual parser
functions with temporary synthetic JSONL records (no disk/session
discovery). Exact ordinary, many-line, and single-line valid title
output parity. The leading-blank case intentionally changes old
"Older prompt" to the latest visible title. Peak Python tracemalloc
bytes measured separately from timing, including JSON decoding and
parser temporaries, not total process memory.

Repeated wall P50/P95/P99 ms:
| workload | before | after | peak traced bytes before -> after |
| --- | --- | --- | --- |
| ordinary x1000 | 6.337/7.096/9.885 | 6.448/7.048/10.607 | 2957 -> 2797 |
| 6000 pasted lines x20 | 22.687/30.840/40.869 | 11.485/15.657/27.951 | 805011 -> 456703 |
| long single line x20 | 10.089/12.127/14.670 | 7.406/8.865/9.212 | 402985 -> 402845 |
| leading-blank pasted prompt x20 | 7.814/8.677/9.385 | 4.026/4.633/4.743 | 252995 -> 100419 |

CPU P50 respectively 6.334 -> 6.455, 22.552 -> 11.368,
10.094 -> 7.411, 7.820 -> 4.049 ms.
Independent final run ordinary 5.366 -> 5.507, many lines
22.483 -> 11.591, long single 10.534 -> 7.673, leading blank
8.222 -> 4.261 ms. The first regex-only implementation was discarded
because it added roughly 16% to ordinary tiny prompts; bounded small
inputs are now essentially unchanged. Tails vary. No actual session,
tool, model, device, native UI, idle CPU or process-wide memory claim.

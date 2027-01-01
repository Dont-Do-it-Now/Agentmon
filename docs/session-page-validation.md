# Passive session-page stability

On a later page, removing an entire earlier page could make all of the nine
previously visible sessions disappear from the screen, although they still
existed in the list. A passive refresh now chooses the page with the greatest
overlap with the prior visible identities, preferring the nearest page when
overlap ties. The first-page behavior, newly running/attention-required
visible sessions, provider filter, acknowledgements and collection policy are
unchanged. If no previously visible identity survives, clamp the existing
page as before.

Reproduction (offline, no provider, session file or HID access):

```sh
git show a01804c16e3fe63618420cc78cc3449d965f95a9:dashboard.py > /tmp/dashboard-before.py
python docs/bench_session_refresh.py /tmp/dashboard-before.py
```

Linux Python 3.12.16, 200 synthetic sessions (50 per provider), first provider
filter, 100 randomized paired samples after eight warmups, 100 refreshes per
sample. Original third page retained **0/9** visible sessions after its first
nine entries disappeared. Updated third-page anchor retained **9/9** on the
new second page. A separate one-item removal retained 8/9 on the same page;
a new visible input-required session still returns to page one.

Measured microseconds per refresh (P50/P95/P99):

| Fixture | Before | After |
|---|---|---|
| Unchanged | 85.905 / 106.979 / 112.159 | 82.409 / 90.777 / 125.102 |
| Passive removal | 80.672 / 108.382 / 131.590 | 91.707 / 119.409 / 146.139 |

The ~11µs median overhead on passive removal buys stable page location; no
general speedup is claimed. Unit tests use a stub deck and actual dashboard
page rendering path: both original failing provider/all cases pass, and the
full 45-case suite passes. No actual Windows hardware, sessions, or idle CPU
measurement.

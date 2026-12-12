# Off the Curve (final project)

Finding abnormal positioning in options on futures. A "chunk" is one abnormal cluster of open interest.

Not pushed yet. Everything runs locally with the course venv: from this folder, `../../venv/bin/python <script>`.

## Daily use

```
../../venv/bin/python kalshi_probe.py      # Kalshi odds -> data/kalshi/ (optional cross-check)
../../venv/bin/python fetch_oi.py --pull     # LSEG -> data/rows.csv.gz (Workspace open)
../../venv/bin/python checks.py              # engine checks -> data/checks.json (optional, ~4 min)
../../venv/bin/python build.py               # engine + tests -> data/oi_data.js, data/outcomes.csv
open index.html
```

## Extra pulls

```
fetch_oi.py --pull --assets SI,HG,6J                    # re-pull a few markets (rebuilds the combined file)
fetch_oi.py --discover --assets ES,NQ,ZN                # list every option series LSEG has (monthly vs weekly)
fetch_oi.py --probe-expired --assets CL,ES --start 2026-03-23
                                                        # find LSEG's codes for options that already expired
fetch_oi.py --pull-expired --assets CL,ES --start 2026-02-23 --end 2026-04-30 --out event_spring
build.py --rows data/rows_event_spring.csv.gz --out event_spring   # then index.html?data=event_spring
fetch_oi.py --pull --assets NVDA --out nvda             # Nvidia's own options (case study)
build.py --rows data/rows.csv.gz,data/rows_nvda.csv.gz  # main dashboard + the Nvidia case study
```

## Files

| File | What it does |
|---|---|
| `assets.py` | markets, LSEG codes, contract sizes, monthly-expiry rules, scheduled events, the standard row format |
| `fetch_oi.py` | LSEG -> standard rows (the only files that talk to LSEG, with `fetch_extra.py`; Sanji could replace them) |
| `chunks.py` | the engine: fair curve, chunk detection, day-by-day tracking, storm / crowd / divergence, noise test, Focus |
| `research.py` | preliminary tests: direction, credit-spread P&L, magnet, quiet/loud rule, event scorecards, outcome log |
| `flow.py` | quiet vs loud builds: implied vol backed out of every settle (Black-76), vol change while OI grew |
| `events_lib.py` | the event library (add new events here) |
| `kalshi_probe.py` | pulls Kalshi outcome markets (Fed, CPI, Nvidia CEO, Iran, recession) and their daily odds -> data/kalshi/ |
| `kalshi_chain.py` | turns Kalshi odds into daily indexes mapped to our futures; flags chunks Kalshi agrees / disagrees with |
| `checks.py` | engine checks: plant-and-find, no look-ahead, noise-bar stability |
| `gaps.py` | data coverage / missing-day check |
| `build.py` | rows -> `data/oi_data.js` for the page |
| `demo_data.py` | simulated rows with planted cases |
| `index.html` | the dashboard |

## How it decides what to show

1. **Chunks** start when a contract is off the fair curve (judged on moneyness bins) and rising, or building far
   faster than its normal wiggle. Each one is followed every day: new, growing, holding, shrinking, done.
2. **Build strength**: how much the chunk's total grew over 10 days vs its own day-to-day wiggle.
3. **Noise test**: the engine is re-run on shuffled copies of the data (each contract's daily changes in random
   order). The Focus bar is the lowest strength where noise is at most 10% of what clears it.
4. **Size shock**: a one-day add bigger than 99.8% of all daily adds that market has seen also clears the bar.
5. **Storm / tide / divergence**: in a storm a chunk must stand out from that day's other builds; building against
   the crowd, or while price and new money disagree, adds points.
6. **Estimated days** (LSEG missing a day) are filled, drawn dotted, and never used.

All thresholds live in `CFG` at the top of `chunks.py`.

<div align="center">

# FINTECH 535 · Advanced Design & Algorithmic Trading Systems

**Options strategies, live trading signals and market-microstructure research, built over one semester at Duke.**

[**Live site →**](https://bigjayjayhuang.github.io/FIN---Adv-Algo-Trading/) &nbsp;·&nbsp;
[Final project: Off the Curve](https://bigjayjayhuang.github.io/FIN---Adv-Algo-Trading/oi/) &nbsp;·&nbsp;
[Thesis: Footprints Before the News](https://bigjayjayhuang.github.io/FIN---Adv-Algo-Trading/thesis/)

<sub>Jason Huang · Duke FinTech M.Eng. · Fall 2026 · Prof. Jacob Vestal</sub>

<img src="preview.png" alt="Course landing page: one card per project, each previewing the live page" width="860">

</div>

---

## What's in here

Every project is a standalone page on GitHub Pages: open it and it runs, no install needed. Three of them also run themselves every night through GitHub Actions.

| | Project | What it is | Runs |
|---|---|---|---|
| <img src="oi/logo.svg" alt="" width="22"> | [**Off the Curve**](https://bigjayjayhuang.github.io/FIN---Adv-Algo-Trading/oi/) · [`oi/`](oi/) | **Final project.** Finding abnormal positioning in options on futures: finds abnormally large, growing clusters of open interest in options on futures, follows each one day by day, tests them against shuffled noise and real events, and shows only what clears the bar. | daily (LSEG) |
| 📜 | [**Footprints Before the News**](https://bigjayjayhuang.github.io/FIN---Adv-Algo-Trading/thesis/) · [`thesis/`](thesis/) | **Final project, part 1.** Investment thesis on spotting informed trading before the headline: quiet volume, breaks from the cross-asset web, minute bursts, options flow and greeks, prediction-market jumps. | nightly Action |
| 🌙 | [**Sleeper / Striker**](https://bigjayjayhuang.github.io/FIN---Adv-Algo-Trading/final-cycle/) · [`final-cycle/`](final-cycle/) | Sells theta when the options tape is quiet, follows irregular one-sided flow when it isn't, and writes `open_orders.json` for Sanji, the course's order filler. | nightly Action |
| 🛞 | [**The Wheel**](https://bigjayjayhuang.github.io/FIN---Adv-Algo-Trading/hw3/) · [`hw3/`](hw3/) | INTC wheel backtest: puts sized off a 3-tier realized-vol regime while flat, covered calls sized off cost basis while holding, with a stated thesis checked against the result. | |
| 📐 | [**Poor Man's Covered Call**](https://bigjayjayhuang.github.io/FIN---Adv-Algo-Trading/hw2/) · [`hw2/`](hw2/) | DAL diagonal spread vs a real covered call and buy-and-hold: the $0-margin case for less capital at more risk. | |
| 📞 | [**Covered Calls**](https://bigjayjayhuang.github.io/FIN---Adv-Algo-Trading/hw1_2/) · [`hw1_2/`](hw1_2/) | Weekly AAPL covered-call backtest with blotter, ledger, Reg T margin and NAV path, plus a more aggressive variant side by side. | |
| 🔍 | [**UUUU Options Sparsity**](https://bigjayjayhuang.github.io/FIN---Adv-Algo-Trading/hw1/) · [`hw1/`](hw1/) | How thin expired-options data really is: UUUU call mids by strike and days to expiry. | |

---

## <img src="oi/logo.svg" alt="" width="34" align="top"> Final project: Off the Curve

*Finding abnormal positioning in options on futures.* A "chunk" is one abnormal cluster of open interest: neighbouring strikes, same expiry and side, sitting far off the curve the rest of the market follows.

> **Question:** when someone takes a big position before news, does it show up in options open interest first, and can you trade it?

Open interest only rises when a contract is actually opened and **held**, so unlike volume it can't be faked with orders that get cancelled. The engine watches options on futures across stocks, rates, energy and metals (ES, NQ, ZN, SOFR, crude, natural gas, gold, with silver, copper and yen next), out to six months.

### How it works

```mermaid
flowchart LR
    A[LSEG Workspace<br/>daily OI, settles, IV] -->|fetch_oi.py| B[Standard rows<br/>one per contract per day]
    S[Sanji<br/>same format] -.->|drop-in| B
    B --> C[Fair curve<br/>moneyness bins]
    C --> D[Chunks<br/>off-curve or abnormal build]
    D --> E[Follow daily<br/>new → growing → shrinking → done]
    E --> F[Noise test<br/>engine re-run on shuffled data]
    E --> G[Context<br/>storm · crowd lean · divergence · quiet/loud]
    F --> H[Focus view<br/>only what clears the bar]
    G --> H
    H --> I[Dashboard + outcome log<br/>+ trade idea]
```

- **Fair curve:** judged on moneyness bins, not single strikes. Traders crowd round strikes ($4,100 gold, 7,000 S&P), so a strike-by-strike curve makes every round strike look 100x abnormal.
- **Build strength:** how far a chunk's total grew over 10 days compared with its own day-to-day wiggle. Positions piled on day after day score high; one random-sized trade doesn't.
- **Noise test:** the whole engine is re-run on copies of the data where each contract's daily changes are shuffled in time. Whatever it still finds is noise. The Focus bar is set so that at most ~10% of what's shown is expected to be noise (a false discovery rate), so calm stretches show little and busy ones show more, with no fixed top-N.
- **Context layers:** *storm mode* (when a whole market churns, a chunk must stand out from that day's other builds), the crowd's *lean* (which side got the new money), *divergence* (price one way, new money the other) and *quiet vs loud builds* (implied vol backed out of every settle with Black-76: did someone pay up while the position grew?).
- **Honest data handling:** a day LSEG is missing is filled with the average of the days around it, **marked estimated, and never used** to flag, grow or score anything.

### What the testing found

All results are on ~60 trading days and labeled preliminary on the page. Every test compares against the same thing done on random days.

| Finding | Result |
|---|---|
| **Chunks predict *that* a move is coming** | After a chunk in Focus, markets moved **1.25x** what options had priced in, vs 0.96x on random days (p ≈ 0.005) |
| **Going against the crowd** | Chunks that disagree with their market's lean did better on direction and spread P&L (rank corr −0.29, p ≈ 0.002). Holds for both risk-on and risk-off chunks |
| **Quiet vs loud builds** | Credit spreads with quiet builds and against loud ones: **+5.7% per trade on risk vs −0.7%** on random days (58 trades, p ≈ 0.01) |
| **Signals combine** | A combined score fit on one half of the dates predicted the other half in **all 6** out-of-sample tests |
| **Kalshi as a warning light** | Prediction-market odds moved *after* the options (Nvidia comeback, Fed hike, oil drop). But when the linked Kalshi markets moved against a chunk, it was wrong about 2 times in 3 (32% hit rate, −4.8% spread return) |
| **Direction on its own** | ❌ A coin flip (~50%). The thesis expected more |
| **"Paying up = informed"** | ❌ Reversed: loud builds went the wrong way |
| **Engine checks** | ✅ No look-ahead (0 mismatches) · stable noise bar · fake builds planted in real data are found |

**Events:** before Jensen Huang was reinstated at Nvidia, strong chunks pointed up 11 vs 4 and NQ showed divergence for three straight days; before the Oct 30 sell-off and the oil drop, crude chunks pointed down 11 vs 4. It missed the scandal breaking: daily data can't see a trade placed minutes before a headline.

**The thesis, revised:** footprints tell you *that* a move is coming more than *which way*. Direction comes from *who* is positioning.

### Run it

```bash
cd oi
python fetch_oi.py --pull      # LSEG Workspace open → data/rows.csv.gz
python checks.py               # engine checks (plant-and-find, look-ahead, noise-bar stability)
python build.py                # engine + tests → data/oi_data.js
open index.html
```

`python build.py --demo` runs the whole thing on simulated data with planted cases, no LSEG needed. Every threshold lives in `CFG` at the top of [`oi/chunks.py`](oi/chunks.py). More in [`oi/README.md`](oi/README.md).

---

## ⚙️ Automation

| Workflow | When | What it does |
|---|---|---|
| [`thesis-tracker.yml`](.github/workflows/thesis-tracker.yml) | after every US close | Re-scores 41 assets on the thesis's footprints and republishes the tracker |
| [`nightly.yml`](.github/workflows/nightly.yml) | weeknights | Runs Sleeper / Striker and commits `open_orders.json` for Sanji |
| Sanji (course server) | daily | Reads `open_orders.json`, fills orders, and writes `price_history.json` / `mkt/` back into this repo |

Orders are checked locally against the [Sanji order spec](https://jakevestal.github.io/server-logic-533/order.html) ([`final-cycle/sanji.py`](final-cycle/sanji.py)) before they're written, so nothing gets rejected for format.

---

## 🗂 Repo layout

```
├── index.html              course landing page (live previews of every project)
├── oi/                     final project: Off the Curve (abnormal open interest engine + dashboard)
│   ├── fetch_oi.py         LSEG → standard rows (the only part that talks to LSEG)
│   ├── chunks.py           the engine: fair curve, chunks, tracking, context, noise test
│   ├── flow.py             quiet vs loud builds (Black-76 implied vol from settles)
│   ├── research.py         direction, spread P&L, volatility, signal map, event scorecards
│   ├── checks.py           plant-and-find, no look-ahead, noise-bar stability
│   └── events_lib.py       Nvidia and oil events used as test cases
├── thesis/                 Footprints Before the News: thesis page + nightly tracker
├── final-cycle/            Sleeper / Striker: signals, pricing, backtest, Sanji orders
├── hw1 … hw3/              options backtests (covered calls, diagonals, the wheel)
├── open_orders.json        tonight's orders for Sanji
└── price_history.json      written back by Sanji
```

## 🧰 Built with

Python (pandas, NumPy, SciPy) · LSEG Data Library · Kalshi API · yfinance · GitHub Actions · GitHub Pages · plain HTML/CSS/JS with hand-drawn SVG charts (Plotly only for the 3D surface) · Polymarket & Kalshi public APIs (thesis tracker)

## 📚 References

- Pan & Poteshman (2006), *The Information in Option Volume for Future Stock Prices*
- Cremers & Weinbaum (2010), *Deviations from Put-Call Parity and Stock Return Predictability*
- Xing, Zhang & Zhao (2010), *What Does the Individual Option Volatility Smirk Tell Us About Future Equity Returns?*
- Benjamini & Hochberg (1995), *Controlling the False Discovery Rate* (the idea behind the Focus bar)
- Hoeffding (1963), *Probability Inequalities for Sums of Bounded Random Variables* (go/no-go on hit rates)

---

<div align="center"><sub>Coursework for FINTECH 535 at Duke University. Nothing here is investment advice: every strategy is a research exercise, most results are preliminary, and several of them say so loudly.</sub></div>

"""
Simulated open-interest history in the standard row format (see assets.py), so the engine and
the dashboard can be built and checked before real LSEG data flows.

Normal behaviour: open interest piles up near the money, fades out-of-the-money, is thinner far
out in time, has the usual bumps on round strikes, and drifts a little day to day.

Planted cases (each one maps to an edge case the engine has to get right):
  NQ  Feb puts, -10%     steady 4-week build, then the last week unwinding  -> SHRINKING (prof's Oct->Feb example)
  ES  May puts, -8%  \
  ZN  May calls, +2%  }  same two weeks, all risk-off bets                  -> GROWING + confirmed across markets
  GC  May calls, +6% /
  CL  Jan puts, -12%     one huge day, nothing after                        -> one-day spike ("someone being dumb")
  SI  Feb calls          two strikes jump by the same amount the same day   -> looks like a spread
  SR3 Jan calls          builds into an expiry two days after CPI           -> scheduled event
  HG  Jan calls          builds while the Dec contracts empty out           -> roll, not a bet
  6J  puts, -5%          the same build happened a quarter ago              -> repeats on a calendar (routine hedger)
  NG  whole market missing one day, a few contracts another day             -> data gaps
"""
from __future__ import annotations

import math
from datetime import date, timedelta

import numpy as np
import pandas as pd

from assets import ASSETS, MAIN_ASSETS

PX0 = {"ES": 6800, "NQ": 25000, "ZN": 112.5, "SR3": 96.4, "CL": 62.0, "NG": 4.1, "GC": 4150, "SI": 52.0, "HG": 5.1, "6J": 0.0066}
VOL = {"ES": .16, "NQ": .22, "ZN": .06, "SR3": .25, "CL": .35, "NG": .6, "GC": .2, "SI": .32, "HG": .24, "6J": .1}
BASE_OI = {"ES": 9000, "NQ": 2500, "ZN": 30000, "SR3": 40000, "CL": 8000, "NG": 6000, "GC": 4000, "SI": 1500, "HG": 1200, "6J": 2000}


def third_friday(y, m):
    d = date(y, m, 15)
    while d.weekday() != 4:
        d += timedelta(days=1)
    return d


def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs(S, K, T, v, call):
    T = max(T, 1 / 365)
    if S <= 0 or K <= 0:
        return 0.0
    d1 = (math.log(S / K) + 0.5 * v * v * T) / (v * math.sqrt(T))
    d2 = d1 - v * math.sqrt(T)
    return S * ncdf(d1) - K * ncdf(d2) if call else K * ncdf(-d2) - S * ncdf(-d1)


def make(end: date = date(2026, 12, 3), days: int = 70, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = list(pd.bdate_range(end=pd.Timestamp(end), periods=days).date)
    n = len(dates)
    T_ = n - 1
    expiries = [third_friday(y, m) for y, m in [(2026, 9), (2026, 10), (2026, 11), (2026, 12), (2027, 1), (2027, 2),
                                                (2027, 3), (2027, 4), (2027, 5), (2027, 6)]]
    rows = []
    for a, spec in ((k, ASSETS[k]) for k in MAIN_ASSETS):
        pvol = 0.004 if a == "SR3" else VOL[a] * 0.45        # keep the demo price path near where the plants are
        px = PX0[a] * np.exp(np.cumsum(rng.normal(0, pvol / math.sqrt(252), n)))
        step = spec["strike_step"]
        span = PX0[a] * spec["bin_pct"] / 100 * 13
        k_step = max(step, round((span * 2 / 34) / step) * step)
        strikes = np.round(np.arange(PX0[a] - span, PX0[a] + span + k_step / 2, k_step) / step) * step
        state = {}
        for e in expiries:
            for K in strikes:
                for cp in "CP":
                    state[(e, float(K), cp)] = None
        iv_shift = {}
        for t, d in enumerate(dates):
            S = float(px[t])
            for (e, K, cp), oi in state.items():
                dte = (e - d).days
                if dte < 0:
                    continue
                if (e - dates[0]).days > 200 and dte > 200:   # not listed yet
                    continue
                m = K / S - 1
                if oi is None:
                    width = 0.05 + 0.10 * min(dte, 200) / 200
                    skew = (m < 0) if cp == "P" else (m > 0)
                    shape = math.exp(-abs(m) / width) * (1.4 if skew else 0.7)
                    tfac = 0.35 + math.exp(-((dte - 60) / 90) ** 2)
                    round_k = 1.5 if abs((K / (k_step * 4)) - round(K / (k_step * 4))) < 1e-6 else 1.0
                    oi = BASE_OI[a] * shape * tfac * round_k * rng.lognormal(0, 0.25)
                else:
                    oi = oi * (1 + rng.normal(0.004, 0.012))
                state[(e, K, cp)] = max(oi, 0.0)

            # ---- planted cases -------------------------------------------------------------
            def bump(asset, exp_ym, mlo, mhi, side, t0, t1, per_day, t_from=None):
                if a != asset or not (t0 <= t <= t1):
                    return
                ey, em = exp_ym
                for (e, K, cp) in state:
                    if e.year == ey and e.month == em and cp == side and mlo <= K / PX0[a] - 1 <= mhi and state[(e, K, cp)] is not None:
                        state[(e, K, cp)] += BASE_OI[a] * per_day
                        iv_shift[(e, K, cp)] = iv_shift.get((e, K, cp), 0) + (0.004 if per_day > 0 else -0.002)

            bump("NQ", (2027, 2), -0.115, -0.085, "P", T_ - 30, T_ - 6, 0.55)
            bump("NQ", (2027, 2), -0.115, -0.085, "P", T_ - 5, T_, -1.9)
            for asset, ym, lo, hi, side in [("ES", (2027, 5), -0.095, -0.065, "P"), ("ZN", (2027, 5), 0.012, 0.03, "C"),
                                            ("GC", (2027, 5), 0.045, 0.075, "C")]:
                bump(asset, ym, lo, hi, side, T_ - 11, T_, 0.6)
            bump("CL", (2027, 1), -0.14, -0.10, "P", T_ - 3, T_ - 3, 9.0)
            bump("SR3", (2027, 1), 0.0, 0.004, "C", T_ - 9, T_, 0.5)
            bump("HG", (2027, 1), -0.03, 0.03, "C", T_ - 8, T_, 0.5)
            bump("HG", (2026, 12), -0.03, 0.03, "C", T_ - 8, T_, -0.45)
            bump("6J", (2026, 12), -0.065, -0.035, "P", T_ - 58, T_ - 52, 0.6)
            bump("6J", (2027, 3), -0.065, -0.035, "P", T_ - 6, T_, 0.6)
            if a == "SI" and t == T_:
                exp = [e for e in expiries if (e.year, e.month) == (2027, 2)][0]
                ks = sorted(K for (e, K, cp) in state if e == exp and cp == "C" and K > S * 1.08)[:6]
                for K in (ks[1], ks[4]):
                    state[(exp, K, "C")] += BASE_OI[a] * 6

            if a == "NG" and t == T_ - 4:
                continue                                   # whole market missing that day
            for (e, K, cp), oi in state.items():
                if oi is None or (e - d).days < 0:
                    continue
                if a == "NG" and t == T_ - 2 and abs(K / S - 1) < 0.05 and cp == "C":
                    continue                               # a few contracts missing
                dte = (e - d).days
                v = VOL[a] * (1 + 0.6 * (K / S - 1) ** 2 * 10) + iv_shift.get((e, K, cp), 0)
                prem = bs(S, K, dte / 365, v, cp == "C")
                rows.append((d.isoformat(), a, f"{spec['lseg_root']}{e:%y%m%d}{cp}{K:g}", e.isoformat(), K, cp,
                             round(oi), round(prem, 6), round(v, 4), round(oi * abs(rng.normal(0.04, 0.02))), round(S, 6)))
    df = pd.DataFrame(rows, columns=["date", "asset", "ric", "expiry", "strike", "cp", "oi", "settle", "iv", "volume", "und"])
    return df


if __name__ == "__main__":
    import os
    df = make()
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "demo_rows.csv.gz")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    df.to_csv(out, index=False)
    print(len(df), "rows ->", out)

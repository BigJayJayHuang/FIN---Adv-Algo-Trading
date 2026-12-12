"""
Kalshi -> futures "chain": turn Kalshi outcome markets into daily indexes, map each index to the futures it should
move (and which way), then test (A) whether the chain is real, (B) whether it helps the chunks, (C) the events.

Exploration only - not wired into the engine. Reads data/kalshi/{markets,daily}.csv from kalshi_probe.py.
"""
from __future__ import annotations

import datetime as dt
import math

import numpy as np
import pandas as pd

# index -> (what it measures, which futures it should move: +1 = index up pushes the price up)
CHAIN = {
    "jensen_return": ("Odds Jensen Huang is Nvidia's next CEO (comeback)", {"NQ": +1, "ES": +1}),
    "jensen_out":    ("Odds Jensen Huang leaves as Nvidia CEO before 2027", {"NQ": -1, "ES": -1}),
    "fed_hike":      ("Odds the Fed hikes by Dec 31, 2026", {"SR3": -1, "ZN": -1, "ES": -1, "NQ": -1, "GC": -1}),
    "fed_dec_rate":  ("Expected fed funds upper bound after the Dec 2026 meeting", {"SR3": -1, "ZN": -1, "ES": -1, "NQ": -1, "GC": -1}),
    "cuts_2026":     ("Expected number of Fed cuts in 2026", {"SR3": +1, "ZN": +1, "ES": +1, "NQ": +1, "GC": +1}),
    "cpi_next":      ("Expected next CPI print (MoM), next unreleased month", {"SR3": -1, "ZN": -1, "GC": +1}),
    "recession":     ("Odds of a US recession (2026 and 2027 averaged)", {"ES": -1, "NQ": -1, "ZN": +1, "SR3": +1, "GC": +1, "CL": -1}),
    "iran_deal":     ("Odds of a US-Iran nuclear deal before 2027", {"CL": -1, "ES": +1}),
    "hormuz_normal": ("Odds Hormuz traffic is back to normal before 2027", {"CL": -1, "NG": -1}),
}


def load(path="data/kalshi"):
    m = pd.read_csv(f"{path}/markets.csv")
    d = pd.read_csv(f"{path}/daily.csv")
    # Kalshi's daily candle ends at midnight ET (05:00 UTC): label it with the ET trading day it covers
    d["date"] = (pd.to_datetime(d["date"]) - pd.Timedelta(days=1)).dt.date
    spread = d["ask"] - d["bid"]
    mid = (d["bid"] + d["ask"]) / 2
    ok = (d["bid"] > 0) & (d["ask"] < 100) & (spread <= 20)
    d["p"] = np.where(ok, mid, d["close"]) / 100.0
    d = d.sort_values(["ticker", "date"])
    d["p"] = d.groupby("ticker")["p"].ffill()
    return m, d


def _series(d, ticker):
    s = d[d["ticker"] == ticker].set_index("date")["p"]
    return s[~s.index.duplicated()]


def _ladder_expect(d, m, event, step):
    """'Above K' ladder -> expected value: lowest strike + sum of P(above K) * step."""
    mk = m[(m["event"] == event) & m["floor_strike"].notna()].sort_values("floor_strike")
    if mk.empty:
        return pd.Series(dtype=float)
    cols = {r.floor_strike: _series(d, r.ticker) for r in mk.itertuples()}
    df = pd.DataFrame(cols).sort_index().ffill()
    ks = sorted(df.columns)
    return ks[0] + (df[ks].clip(0, 1).fillna(0).sum(axis=1)) * step


def _exact_expect(d, m, event):
    """'Exactly N' ladder -> expected N (probabilities renormalised)."""
    mk = m[(m["event"] == event) & m["floor_strike"].notna()]
    df = pd.DataFrame({r.floor_strike: _series(d, r.ticker) for r in mk.itertuples()}).sort_index().ffill().fillna(0)
    tot = df.sum(axis=1).replace(0, np.nan)
    return (df * np.array(df.columns, float)).sum(axis=1) / tot


def build_indexes(m, d):
    idx = {}
    idx["jensen_return"] = _series(d, "KXNVDACEO-29JAN-JENS").combine_first(_series(d, "KXJOINJENSENHUANG-27JAN-NVDA"))
    idx["jensen_out"] = _series(d, "KXCEONVDA-01JAN33-01JAN27")
    idx["fed_hike"] = _series(d, "KXFEDHIKE-2-26DEC31")
    idx["fed_dec_rate"] = _ladder_expect(d, m, "KXFED-26DEC", 0.25)
    idx["cuts_2026"] = _exact_expect(d, m, "KXRATECUTCOUNT-26DEC31")
    # next unreleased CPI month: on each day, the CPI event closing soonest after it
    cpi_events = (m[m["series"] == "KXCPI"].groupby("event")["close_time"].first().map(lambda x: pd.Timestamp(x).date()))
    cpi = {ev: _ladder_expect(d, m, ev, 0.1) for ev in cpi_events.index}
    days = sorted(set(d["date"]))
    vals = {}
    for day in days:
        nxt = [(c, ev) for ev, c in cpi_events.items() if c > day and day in cpi[ev].index]
        if nxt:
            vals[day] = cpi[min(nxt)[1]].get(day)
    idx["cpi_next"] = pd.Series(vals, dtype=float)
    r26, r27 = _series(d, "KXRECSSNBER-26"), _series(d, "KXRECSSNBER-27")
    idx["recession"] = pd.concat([r26, r27], axis=1).mean(axis=1)
    idx["iran_deal"] = _series(d, "KXUSAIRANAGREEMENT-27")
    idx["hormuz_normal"] = _series(d, "KXHORMUZNORM-26MAR17-B270101")
    return {k: v.dropna().sort_index() for k, v in idx.items() if len(v.dropna()) >= 5}


def deltas_on(idx: dict, trade_days):
    """Index change from one futures trading day to the next (weekend moves land on Monday)."""
    out = {}
    for k, s in idx.items():
        s2 = s.reindex(sorted(set(s.index) | set(trade_days))).ffill()
        v = s2.reindex(trade_days)
        out[k] = v.diff()
    return pd.DataFrame(out, index=trade_days)


# ----------------------------------------------------------------------------
# using the lag: (1) "not priced in yet" and (2) exit when Kalshi catches up
# ----------------------------------------------------------------------------
AGREE_Z = 4.0     # summed 5-day move (robust z) that counts as Kalshi agreeing / disagreeing with a chunk


def zscores(D: pd.DataFrame):
    """Each index's daily change in robust z (how unusual a move it is for that index)."""
    Z = D.copy()
    for k in Z:
        s = D[k].dropna()
        sc = (s - s.median()).abs().median() * 1.4826
        if not sc or sc != sc:
            sc = s.std() or 1.0
        Z[k] = D[k] / sc
    return Z


def linked(asset):
    return {k: mp[asset] for k, (_, mp) in CHAIN.items() if asset in mp}


def priced_in(asset, direction, day, Z, days, back=5):
    """How much the linked Kalshi markets already moved the chunk's way over the last `back` trading days, in z.
    Near 0 = Kalshi hasn't caught on (not priced in yet). Big positive = Kalshi already moved the chunk's way."""
    if day not in days:
        return None
    i = days.index(day)
    win = days[max(0, i - back + 1): i + 1]
    tot, n = 0.0, 0
    for k, sg in linked(asset).items():
        if k in Z:
            v = Z[k].reindex(win).dropna()
            if len(v):
                n += 1
                tot += float(v.sum()) * sg * direction
    return None if n == 0 else tot


def catch_up_day(asset, direction, start, end, Z, days, z_hit=2.0):
    """First trading day after `start` (up to `end`) when a linked Kalshi market jumps the chunk's way by z_hit+
    in one day: the crowd has caught up, so the edge is out."""
    if start not in days:
        return None
    for d in days[days.index(start) + 1:]:
        if d > end:
            break
        for k, sg in linked(asset).items():
            if k in Z and d in Z[k].index:
                v = Z[k].get(d)
                if v == v and v is not None and v * sg * direction >= z_hit:
                    return d
    return None

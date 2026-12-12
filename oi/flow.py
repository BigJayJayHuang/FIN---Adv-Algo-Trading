"""
Buyer or seller? Open interest rises the same way whether someone bought or sold the option. The price tells
the difference: if the option's implied vol rose while its open interest grew, someone was paying up (buyers).
If implied vol fell while open interest grew, someone was hitting bids (sellers).

We back out implied vol ourselves from every option's settle price (Black-76 on the future), so this works
for every market, including gold and the 10-year where LSEG gives no implied vol.

    side_of(chunk)  -> "buyers" / "sellers" / "unclear", and the vol change (in vol points) behind it
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
from scipy.stats import norm


def black76_iv(price, F, K, T, cp, iters=60):
    """Vectorised implied vol by bisection (no discounting: rates move it far less than the noise here)."""
    price, F, K, T = (np.asarray(x, float) for x in (price, F, K, T))
    call = np.asarray(cp) == "C"
    lo, hi = np.full(price.shape, 1e-4), np.full(price.shape, 5.0)
    intrinsic = np.where(call, np.maximum(F - K, 0), np.maximum(K - F, 0))
    ok = (price > intrinsic + 1e-12) & (T > 0) & (F > 0) & (K > 0)
    sT = np.sqrt(np.maximum(T, 1e-9))
    for _ in range(iters):
        mid = (lo + hi) / 2
        d1 = (np.log(F / K) + 0.5 * mid ** 2 * T) / (mid * sT)
        d2 = d1 - mid * sT
        val = np.where(call, F * norm.cdf(d1) - K * norm.cdf(d2), K * norm.cdf(-d2) - F * norm.cdf(-d1))
        hi = np.where(val > price, mid, hi)
        lo = np.where(val > price, lo, mid)
    iv = (lo + hi) / 2
    iv[~ok | (iv > 4.9)] = np.nan
    return iv


def add_iv(df: pd.DataFrame) -> pd.DataFrame:
    """Our own implied vol for every real row with a settle price, and its day-over-day change per contract."""
    df = df.copy()
    real = (df["est"] == 0) & df["settle"].notna() & (df["settle"] > 0)
    T = df["dte"].clip(lower=1) / 365.0
    df["iv_bs"] = np.nan
    df.loc[real, "iv_bs"] = black76_iv(df.loc[real, "settle"], df.loc[real, "und"], df.loc[real, "strike"],
                                       T[real], df.loc[real, "cp"])
    df = df.sort_values(["ric", "date"])
    df["d_iv"] = df.groupby("ric")["iv_bs"].diff()
    return df


def classify(chunks: dict, df: pd.DataFrame, min_pts=0.3):
    """For each chunk: on the days it grew, weight each strike's vol change by how much open interest it added.
    Vol up while adding = a LOUD build (someone paying up). Vol down while adding = a QUIET build (open interest
    piling up while the option got cheaper vs the market). Under min_pts vol points = unclear.
    It compares with the same day's average vol change for that market and expiry, so a market-wide vol move
    (everyone's vol up on a selloff) doesn't get mistaken for one side paying up."""
    d = df[(df["est"] == 0) & df["d_iv"].notna()].copy()
    mkt = d.groupby(["asset", "expiry", "date"])["d_iv"].median().rename("mkt_div")
    d = d.join(mkt, on=["asset", "expiry", "date"])
    d["rel"] = d["d_iv"] - d["mkt_div"]
    look = {(r.asset, r.cp, r.expiry, r.strike, r.date): (r.rel, r.d1) for r in
            d[["asset", "cp", "expiry", "strike", "date", "rel", "d1"]].itertuples(index=False)}
    res = {}
    for c in chunks.values():
        num = den = 0.0
        for x in c["series"]:
            if x[1] is None or x[2]:
                continue
            for k in c["strikes"]:
                v = look.get((c["asset"], c["cp"], c["expiry"], k, x[0]))
                if v is None or v[1] is None or v[1] != v[1] or v[1] <= 0 or v[0] != v[0]:
                    continue
                num += v[0] * v[1]
                den += v[1]
        if den <= 0:
            res[c["id"]] = ("unclear", None)
            continue
        pts = num / den * 100                          # vol points, relative to the market that day
        res[c["id"]] = ("loud" if pts >= min_pts else "quiet" if pts <= -min_pts else "unclear", round(pts, 2))
    return res

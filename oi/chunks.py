"""
Open-interest chunks: find them, follow them, tag the edge cases.

A CHUNK is a group of neighbouring strikes (same market, same expiry, same side) whose open
interest stands way above the smooth shape the rest of that expiry follows, and/or that is
growing much faster than that contract normally does. Open interest only rises when a contract
is opened and held, so (unlike volume) it can't be faked with orders that get cancelled.

Pipeline, all pure functions of the standard rows (assets.py):
  1. prep      moneyness = strike / underlying - 1, days to expiry, keep 0-6 months, +-12 buckets
  2. fair      per day/market/side/expiry: a rolling median across strikes = what OI "should" be there
  3. growth    per contract: day-over-day change vs that contract's own normal day-to-day change
  4. detect    contracts that are off the curve OR growing abnormally, glued into neighbour groups
  5. follow    each chunk keeps its strikes; its total OI is tracked every day until it's done:
               NEW -> GROWING / HOLDING -> SHRINKING (smart money taking profit) -> DONE (closed or expired)
  6. tags      the edge cases below lower or raise a chunk's score; nothing is thrown away
  7. output    events (newest first), chunk details, the surface grid for the heat map / 3D view

Every threshold lives in CFG so it can be tuned.
"""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, datetime

import numpy as np
import pandas as pd

from assets import ASSETS, SCHEDULED_EVENTS, EVENT_ASSETS, notional

CFG = {
    "max_dte": 190,            # ~6 months out
    "buckets": 12,             # moneyness buckets each side of the money (width = asset bin_pct)
    "warmup": 10,              # no chunk can start in a market's first 10 trading days (growth needs history)
    # --- the "fair" curve: judged on moneyness bins, not single strikes, because traders crowd round
    #     strikes ($4,100 gold, 7,000 S&P) and a strike-by-strike curve makes every round strike look 100x
    "fair_window": 5,          # bins in the rolling median that defines the fair curve
    "fair_floor": 0.25,        # the fair curve never drops below 25% of the expiry's median bin
    "off_min": 2.0,            # a bin holding 2x+ its fair share = off the curve...
    "rising_10": 0.25,         # ...AND the contract is up 25%+ over 10 days (a bump that just sits there is
                               # the market's normal shape, not a chunk)
    # --- abnormal build: how far a contract's 10-day change is beyond its own normal daily wiggle
    "build_z": 4.0,            # 10-day build >= 4x what random daily wiggles would add up to...
    "build_pct": 0.15,         # ...and +15% over 10 days
    "spike_z": 5.0,            # or one day's change >= 5x its normal daily change and +30% over 5 days
    "spike_pct5": 0.30,
    "min_share": 0.004,        # a flagged contract must hold >= 0.4% of the market's open interest...
    "min_chunk_share": 0.006,  # ...and the whole chunk >= 0.6% when it starts
    "width_bins": 3,           # a chunk spans at most 3 bins of moneyness (stops one chunk eating the curve)
    "reopen_days": 10,         # don't reopen a chunk at the same spot within 10 days of it closing
    "grow_1d": 0.02,           # GROWING: up 2%+ on the day...
    "grow_5d": 0.08,           # ...and 8%+ over 5 days
    "shrink": 0.85,            # SHRINKING: below 85% of its peak
    "done": 0.50,              # DONE: below 50% of its peak (or expired)
    "repeat_days": (50, 80),   # a similar chunk this many trading days earlier = calendar repeat
    "roll_window": 21,         # front expiry within this many days = roll season
    "event_after": 5,          # expiry 0-5 days after a scheduled event = hedging a known date
    # --- storm mode and the crowd
    "storm_z": 2.5,            # a market is "in a storm" when today's open-interest churn is 2.5+ robust
                               # z-scores above its own last 20 days
    "standout_z": 3.0,         # in a storm, a chunk only counts if its build is 3+ robust z above the other
                               # contracts that same day
    "tide": 0.30,              # the crowd "leans" when 30%+ more new OI went to one side (risk-on vs off)
    "crowd": 0.15,             # a chunk agrees / disagrees with the crowd when the lean is 15%+ its way / the other way
    # --- what to show
    "shock_q": 0.998,          # sudden size: a one-day add bigger than 99.8% of all daily adds (3-bin wide)
                               # this market has seen before that day
    "shock_min_share": 0.005,  # ...and at least 0.5% of the market's open interest in one day
    "fdr_q": 0.10,
    "focus_min_usd": 25e6,     # Focus only shows chunks worth $25M+ of notional at their peak             # Focus view: at most ~10% of what's shown should be noise
    "null_runs": 6,            # shuffled copies of the data used to measure noise
    "windows": [10, 30, 0],    # view windows in trading days (0 = everything)
}


# ----------------------------------------------------------------------------
# 1-3: prep, estimated days, fair curve, growth, market-wide stats
# ----------------------------------------------------------------------------
def prep(df: pd.DataFrame, cfg=CFG) -> pd.DataFrame:
    df = df.copy()
    df["date"] = pd.to_datetime(df["date"]).dt.date
    df["expiry"] = pd.to_datetime(df["expiry"]).dt.date
    for c in ("strike", "oi", "settle", "iv", "volume", "und"):
        df[c] = pd.to_numeric(df.get(c), errors="coerce")
    df["est"] = pd.to_numeric(df["est"], errors="coerce").fillna(0).astype(int) if "est" in df else 0
    df["strike"] = df["strike"].round(8)
    df = fill_missing_days(df)
    df["dte"] = [(e - d).days for e, d in zip(df["expiry"], df["date"])]
    df["m"] = df["strike"] / df["und"] - 1
    bw = df["asset"].map(lambda a: ASSETS[a]["bin_pct"] / 100)
    df["bucket"] = np.round(df["m"] / bw).astype("Int64")
    # keep every strike so a contract's history doesn't break when the price moves it in or out of
    # view; only strikes inside the +-12 bucket window can START a chunk or show on the heat map
    keep = (df["dte"] >= 0) & (df["dte"] <= cfg["max_dte"]) & df["oi"].notna()
    df = df[keep].copy()
    df["in_grid"] = df["bucket"].abs() <= cfg["buckets"]
    df["notional"] = [o * notional(a, u) for o, a, u in zip(df["oi"], df["asset"], df["und"])]
    return df.sort_values(["asset", "date", "cp", "expiry", "strike"]).reset_index(drop=True)


def fill_missing_days(df: pd.DataFrame) -> pd.DataFrame:
    """A market day that one market is missing (but most markets have) is filled with the average of the
    day before and the day after, contract by contract, and marked est=1. Estimated rows are drawn on the
    charts but never used to flag, grow, shrink or score anything. Days every market is missing (holidays)
    are left alone."""
    days_by_asset = df.groupby("asset")["date"].apply(lambda s: set(s.unique())).to_dict()
    if len(days_by_asset) < 2:
        return df
    all_days = sorted(set().union(*days_by_asset.values()))
    need = len(days_by_asset) / 2
    market_days = [d for d in all_days if sum(d in s for s in days_by_asset.values()) >= need]
    add = []
    for a, have in days_by_asset.items():
        lo, hi = min(have), max(have)
        for d in market_days:
            if d in have or not (lo < d < hi):
                continue
            prev = max(x for x in have if x < d)
            nxt = min(x for x in have if x > d)
            p = df[(df["asset"] == a) & (df["date"] == prev)].set_index("ric")
            n = df[(df["asset"] == a) & (df["date"] == nxt)].set_index("ric")
            both = p.index.intersection(n.index)
            if not len(both):
                continue
            r = p.loc[both].copy()
            for c in ("oi", "settle", "iv", "und"):
                r[c] = (p.loc[both, c] + n.loc[both, c]) / 2
            r["oi"] = r["oi"].round()
            r["volume"] = np.nan
            r["date"] = d
            r["est"] = 1
            add.append(r.reset_index())
    if add:
        df = pd.concat([df] + add, ignore_index=True)
    return df


def add_fair(df: pd.DataFrame, cfg=CFG) -> pd.DataFrame:
    keys = ["asset", "date", "cp", "expiry"]
    b = df.groupby(keys + ["bucket"], observed=True)["oi"].sum().rename("bin_oi").reset_index()
    b = b.sort_values(keys + ["bucket"])
    w = cfg["fair_window"]
    lb = np.log1p(b["bin_oi"].clip(lower=0))
    b["fair_bin"] = np.expm1(lb.groupby([b[k] for k in keys]).transform(
        lambda s: s.rolling(w, center=True, min_periods=3).median()))
    med = b.groupby(keys)["bin_oi"].transform("median")
    b["fair_bin"] = np.maximum(b["fair_bin"].fillna(med), np.maximum(med * cfg["fair_floor"], 1.0))
    b["off"] = (b["bin_oi"] + 1) / (b["fair_bin"] + 1)
    df = df.drop(columns=[c for c in ("bin_oi", "fair_bin", "off") if c in df]).merge(
        b[keys + ["bucket", "bin_oi", "fair_bin", "off"]], on=keys + ["bucket"], how="left")
    tot = df.groupby(["asset", "date"])["oi"].transform("sum")
    df["share"] = df["oi"] / tot
    return df


def add_growth(df: pd.DataFrame) -> pd.DataFrame:
    """Growth is measured on real days only: an estimated day is skipped, so the day after it is compared
    with the last real day."""
    real = df[df["est"] == 0].sort_values(["ric", "date"]).copy()
    g = real.groupby("ric")["oi"]
    real["d1"] = g.diff()
    real["oi_5"] = g.shift(5)
    real["oi_10"] = g.shift(10)
    sd = real.groupby("ric")["d1"].transform(lambda s: s.abs().shift(1).rolling(20, min_periods=5).median() * 1.4826)
    real["sd"] = sd
    real["gz"] = real["d1"] / sd.replace(0, np.nan)
    real["g5"] = real["oi"] / real["oi_5"] - 1
    real["g10"] = real["oi"] / real["oi_10"] - 1
    # build strength: the 10-day change measured against what 10 ordinary daily wiggles would add up to
    floor = np.maximum(np.maximum(sd.fillna(0), 0.01 * real["oi_10"].fillna(0)), 1.0)
    real["build"] = ((real["oi"] - real["oi_10"]) / (floor * math.sqrt(10))).clip(upper=50)
    real.loc[sd.isna(), "build"] = np.nan
    cols = ["d1", "oi_5", "oi_10", "sd", "gz", "g5", "g10", "build"]
    df = df.drop(columns=[c for c in cols if c in df]).merge(real[["ric", "date"] + cols], on=["ric", "date"], how="left")
    return df.sort_values(["asset", "date", "cp", "expiry", "strike"]).reset_index(drop=True)


def add_market(df: pd.DataFrame, cfg=CFG):
    """Per market and day: churn (storm gauge), the crowd's lean, and how each contract's build compares with
    every other contract that day (for "stands out in the storm")."""
    real = df[(df["est"] == 0) & df["in_grid"] & (df["dte"] > 5)]
    churn = (real.assign(a=real["d1"].abs()).groupby(["asset", "date"])["a"].sum()
             / real.groupby(["asset", "date"])["oi"].sum()).rename("churn").reset_index()
    out = []
    for a, g in churn.groupby("asset"):
        g = g.sort_values("date").copy()
        prev = g["churn"].shift(1)
        med = prev.rolling(20, min_periods=8).median()
        mad = (prev - med).abs().rolling(20, min_periods=8).median() * 1.4826
        g["storm_z"] = (g["churn"] - med) / mad.replace(0, np.nan)
        out.append(g)
    m = pd.concat(out) if out else churn.assign(storm_z=np.nan)
    # crowd lean over 5 days: new open interest on the risk-on side vs the risk-off side
    adds = real.assign(add5=(real["oi"] - real["oi_5"]).clip(lower=0))
    adds["dir"] = [ASSETS[a]["risk_on"] * (1 if cp == "C" else -1) for a, cp in zip(adds["asset"], adds["cp"])]
    on = adds[adds["dir"] > 0].groupby(["asset", "date"])["add5"].sum()
    off = adds[adds["dir"] < 0].groupby(["asset", "date"])["add5"].sum()
    lean = ((on - off) / (on + off).replace(0, np.nan)).rename("lean").reset_index()
    m = m.merge(lean, on=["asset", "date"], how="left")
    m["storm"] = m["storm_z"] >= cfg["storm_z"]
    # divergence: price falling while new positioning leans risk-on (or rising while it leans risk-off).
    # This is the "abnormality inside the abnormality": the crowd's money disagrees with the tape.
    fr = (df[(df["est"] == 0) & (df["dte"] >= 15)].sort_values("dte").groupby(["asset", "date"])["und"].first()
          .rename("front").reset_index().sort_values(["asset", "date"]))
    fr["ret5"] = fr.groupby("asset")["front"].pct_change(5)
    fr["vol5"] = fr.groupby("asset")["front"].pct_change().abs().groupby(fr["asset"]).transform(
        lambda s: s.shift(1).rolling(20, min_periods=8).median()) * 1.4826 * math.sqrt(5)
    m = m.merge(fr[["asset", "date", "front", "ret5", "vol5"]], on=["asset", "date"], how="left")
    risk_ret = m["ret5"] * m["asset"].map(lambda a: ASSETS[a]["risk_on"])
    m["diverge"] = ((risk_ret <= -m["vol5"]) & (m["lean"] >= cfg["tide"])) | ((risk_ret >= m["vol5"]) & (m["lean"] <= -cfg["tide"]))
    # cross-section of builds per market-day
    el = real[real["share"] >= cfg["min_share"] / 4]
    st = el.groupby(["asset", "date"])["build"].agg(bmed="median", bmad=lambda s: (s - s.median()).abs().median() * 1.4826)
    m = m.merge(st.reset_index(), on=["asset", "date"], how="left")
    return m


# ----------------------------------------------------------------------------
# 4-5: detect and follow
# ----------------------------------------------------------------------------
def shock_thresholds(df: pd.DataFrame, cfg=CFG):
    """For each market and day: how big a one-day add (over a 3-bin-wide group of strikes, as a share of the
    market's open interest) has to be to beat `shock_q` of every such add seen BEFORE that day."""
    r = df[(df["est"] == 0) & df["in_grid"]]
    tot = r.groupby(["asset", "date"])["oi"].sum()
    b = r.groupby(["asset", "date", "cp", "expiry", "bucket"], observed=True)["d1"].sum().reset_index()
    b = b.sort_values(["asset", "date", "cp", "expiry", "bucket"])
    b["w3"] = b.groupby(["asset", "date", "cp", "expiry"])["d1"].transform(lambda s: s.rolling(3, min_periods=1).sum())
    b = b.join(tot.rename("tot"), on=["asset", "date"])
    b["w3s"] = b["w3"] / b["tot"]
    thr = {}
    for a, g in b.groupby("asset"):
        past = []
        for d, gd in sorted(g.groupby("date"), key=lambda t: t[0]):
            vals = np.concatenate(past) if past else np.array([])
            if len(past) >= cfg["warmup"]:
                thr[(a, d)] = max(float(np.quantile(vals, cfg["shock_q"])), cfg["shock_min_share"])
            past.append(gd["w3s"].dropna().to_numpy())
    return thr, tot.to_dict()


def flags(day: pd.DataFrame, cfg=CFG):
    """Which contracts look abnormal today. Returns (flag, level_ok, build_ok) boolean Series."""
    real = day["est"] == 0
    level_ok = (day["off"] >= cfg["off_min"]) & (day["share"] >= cfg["min_share"]) & (day["g10"] >= cfg["rising_10"])
    build_ok = (day["build"] >= cfg["build_z"]) & (day["g10"] >= cfg["build_pct"]) & (day["share"] >= cfg["min_share"] / 2)
    spike_ok = (day["gz"] >= cfg["spike_z"]) & (day["g5"] >= cfg["spike_pct5"]) & (day["share"] >= cfg["min_share"] / 2)
    build_ok = build_ok | spike_ok
    flag = (level_ok | build_ok) & day["in_grid"] & real
    return flag.fillna(False), level_ok.fillna(False), build_ok.fillna(False)


def _groups(sub: pd.DataFrame, flag: pd.Series, cfg=CFG):
    """Glue flagged neighbouring strikes (same asset/date/cp/expiry) into groups no wider than width_bins."""
    out = []
    for key, s in sub[flag].groupby(["asset", "cp", "expiry"]):
        same = sub[(sub["asset"] == key[0]) & (sub["cp"] == key[1]) & (sub["expiry"] == key[2])]
        allk = sorted(same["strike"])
        pos = {k: i for i, k in enumerate(allk)}
        und = float(same["und"].median())
        span = cfg["width_bins"] * ASSETS[key[0]]["bin_pct"] / 100 * und
        ks = sorted(s["strike"])
        cur = [ks[0]]
        for k in ks[1:]:
            if pos[k] - pos[cur[-1]] <= 2 and k - cur[0] <= span:     # one quiet strike between still counts
                cur.append(k)
            else:
                out.append((key, cur))
                cur = [k]
        out.append((key, cur))
    return out


def follow(df: pd.DataFrame, cfg=CFG, stats=None):
    """Walk forward one day at a time using only what was known that day (no look-ahead)."""
    dates = sorted(df["date"].unique())
    didx = {d: i for i, d in enumerate(dates)}
    by_date = {d: g for d, g in df.groupby("date")}
    look = {(r.asset, r.cp, r.expiry, r.strike, r.date): (r.oi, r.build, r.est)
            for r in df[["asset", "cp", "expiry", "strike", "date", "oi", "build", "est"]].itertuples(index=False)}
    days_of = {a: sorted(g["date"].unique()) for a, g in df[df["est"] == 0].groupby("asset")}
    rank = {a: {x: i for i, x in enumerate(ds)} for a, ds in days_of.items()}
    thr, mtot = shock_thresholds(df, cfg)
    chunks, events = {}, []
    for d in dates:
        day = by_date[d]
        flag, level_ok, build_ok = flags(day, cfg)
        # warm-up: a market needs `warmup` real days behind it before anything can start
        warm = day["asset"].map(lambda a: rank.get(a, {}).get(d, -1) >= cfg["warmup"])
        flag = flag & warm
        if flag.any():
            for (asset, cp, exp), ks in _groups(day, flag, cfg):
                # a strike belongs to one live chunk only (no double counting)
                owners = {k: c["id"] for c in chunks.values() if c["asset"] == asset and c["cp"] == cp
                          and c["expiry"] == exp and c["state"] != "DONE" for k in c["strikes"]}
                hit = None
                for c in chunks.values():
                    if c["asset"] == asset and c["cp"] == cp and c["expiry"] == exp and c["state"] != "DONE" \
                            and min(ks) <= max(c["strikes"]) * 1.0001 and max(ks) >= min(c["strikes"]) * 0.9999:
                        hit = c
                        break
                if hit:
                    span = cfg["width_bins"] * ASSETS[asset]["bin_pct"] / 100 * hit["und0"]
                    merged = sorted(set(hit["strikes"]) | {k for k in ks if owners.get(k, hit["id"]) == hit["id"]})
                    if merged[-1] - merged[0] <= span:
                        hit["strikes"] = merged
                    continue
                ks = [k for k in ks if k not in owners]
                if not ks:
                    continue
                rows = day[(day["asset"] == asset) & (day["cp"] == cp) & (day["expiry"] == exp) & day["strike"].isin(ks)]
                if float(rows["share"].sum()) < cfg["min_chunk_share"]:
                    continue
                recent_done = any(c["asset"] == asset and c["cp"] == cp and c["expiry"] == exp and c["state"] == "DONE"
                                  and c.get("done_on") is not None and didx[d] - didx[c["done_on"]] <= cfg["reopen_days"]
                                  and min(ks) <= max(c["strikes"]) and max(ks) >= min(c["strikes"]) for c in chunks.values())
                if recent_done and not build_ok[rows.index].any():
                    continue
                cid = f"{asset}-{exp:%b%y}-{cp}{ks[len(ks) // 2]:g}"
                base, n = cid, 2
                while cid in chunks:
                    cid = f"{base}#{n}"
                    n += 1
                chunks[cid] = {"preexisting": rank[asset].get(d) == cfg["warmup"], "open_jump": float(np.nansum(rows["oi"] - rows["oi_10"].fillna(rows["oi"]))),
                               "id": cid, "asset": asset, "cp": cp, "expiry": exp, "strikes": list(ks), "created": d,
                               "state": "NEW", "peak": 0.0, "series": [],
                               "why": "off the curve" if level_ok[rows.index].any() else "abnormal build",
                               "off_at_open": float(rows["off"].max()), "m_center": float(rows["m"].mean()),
                               "und0": float(rows["und"].median())}
        # update every live chunk with today's OI over its strike set
        for c in chunks.values():
            if c["state"] == "DONE":
                continue
            if (c["expiry"] - d).days < 0:
                c["state"] = "DONE"
                c["done_reason"] = "expired"
                c["done_on"] = d
                events.append(_event(c, d, "DONE"))
                continue
            vals = [look.get((c["asset"], c["cp"], c["expiry"], k, d)) for k in c["strikes"]]
            have = [v for v in vals if v is not None and not (isinstance(v[0], float) and math.isnan(v[0]))]
            if not have:
                c["series"].append((d, None, 0, None, None, None))  # data gap, not a shrink
                continue
            est = int(any(v[2] for v in have))
            size = float(np.nansum([v[0] for v in have]))
            bs = [v[1] for v in have if v[1] is not None and not math.isnan(v[1])]
            top_contract = float(max(bs)) if bs and not est else None
            st, add1 = (None, None) if est else _chunk_z(c, d, look, days_of[c["asset"]], rank[c["asset"]])
            sh = None
            if add1 is not None and mtot.get((c["asset"], d)):
                sh = add1 / mtot[(c["asset"], d)]
                t = thr.get((c["asset"], d))
                if t is not None and sh >= t:
                    c.setdefault("shock_days", []).append((d, round(sh, 4)))
            c["series"].append((d, size, est, st, top_contract, sh))
            if est:
                continue                                      # estimated day: drawn, never acted on
            c["peak"] = max(c["peak"], size)
            c["peak_usd"] = max(c.get("peak_usd", 0.0), size * notional(c["asset"], c["und0"]))
            prev_state = c["state"]
            new_state = _state(c, cfg)
            c["state"] = new_state
            if c["created"] == d:
                events.append(_event(c, d, "NEW"))
            elif new_state != prev_state and new_state in ("GROWING", "SHRINKING", "DONE"):
                if new_state == "DONE":
                    c["done_reason"] = "closed out"
                    c["done_on"] = d
                events.append(_event(c, d, new_state))
    return chunks, events


def _chunk_z(c, d, look, days, rank):
    """Chunk build strength on day d: how much the chunk's total OI (all its strikes) grew over the last
    10 real days, measured against the chunk's own day-to-day wiggle over the last 20 days. A position
    that piles up day after day scores high; one random-sized trade on one day scores ~1.4-2.5 at most,
    because its own jump also sets the wiggle. Uses only days up to d."""
    i = rank.get(d)
    if i is None or i < 5:
        return None, None
    win = days[max(0, i - 20): i + 1]
    tot = []
    key = (c["asset"], c["cp"], c["expiry"], tuple(c["strikes"]))
    memo = c.setdefault("_tot", {})
    for x in win:
        if (key, x) not in memo:
            v = [look.get((c["asset"], c["cp"], c["expiry"], k, x)) for k in c["strikes"]]
            memo[(key, x)] = sum(t[0] for t in v if t is not None and t[0] == t[0] and not t[2])
        tot.append(memo[(key, x)])
    tot = np.array(tot, float)
    n = min(10, len(tot) - 1)
    base = tot[-1 - n]
    add = tot[-1] - base
    dd = np.diff(tot)
    rms = math.sqrt(float(np.mean(dd ** 2))) if len(dd) else 0.0
    scale = max(rms, 0.01 * base, 1.0)
    return round(float(add / (scale * math.sqrt(n))), 3), float(tot[-1] - tot[-2])


def _sizes(c):
    return [x[1] for x in c["series"] if x[1] is not None and not x[2]]


def _state(c, cfg):
    s = _sizes(c)
    if not s:
        return c["state"]
    cur, peak = s[-1], c["peak"]
    if peak > 0 and cur <= cfg["done"] * peak:
        return "DONE"
    if peak > 0 and cur <= cfg["shrink"] * peak:
        return "SHRINKING"
    if len(s) >= 2:
        g1 = cur / s[-2] - 1 if s[-2] else 0
        g5 = cur / s[max(0, len(s) - 6)] - 1 if s[max(0, len(s) - 6)] else 0
        if g1 >= cfg["grow_1d"] and g5 >= cfg["grow_5d"]:
            return "GROWING"
        if c["state"] == "GROWING" and g5 >= cfg["grow_5d"]:
            return "GROWING"
    return "NEW" if len(s) == 1 else "HOLDING"


def strength(c, start=None):
    """The chunk's build strength: its strongest 10-day build (in robust z) on any real day since `start`."""
    xs = [x[3] for x in c["series"] if x[3] is not None and (start is None or x[0] >= start)]
    return max(xs) if xs else 0.0


def _event(c, d, kind):
    s = _sizes(c)
    return {"date": d, "chunk": c["id"], "type": kind, "size": s[-1] if s else None}


# ----------------------------------------------------------------------------
# 6: edge-case tags and score
# ----------------------------------------------------------------------------
def _risk_dir(c):
    """+1 = a risk-on bet, -1 = a risk-off bet (assuming the chunk is bought)."""
    return ASSETS[c["asset"]]["risk_on"] * (1 if c["cp"] == "C" else -1)


def tag(chunks: dict, df: pd.DataFrame, cfg=CFG):
    dates = sorted(df["date"].unique())
    last = dates[-1]
    didx = {d: i for i, d in enumerate(dates)}
    asset_days = df.groupby("asset")["date"].apply(set).to_dict()
    for c in chunks.values():
        tags = []
        if c.get("preexisting"):
            tags.append(("preexisting", "Already there when our data starts: we don't know when it was built, so it's left out of the timing tests", 0))
        s = c["series"]
        sizes = _sizes(c)
        diffs = np.diff(sizes) if len(sizes) > 1 else np.array([])
        allup = np.concatenate([[c.get("open_jump", 0.0)], diffs])     # the opening day counts too
        build = allup[allup > 0]
        # growth pattern
        recent = diffs[-5:]
        if len(recent) >= 4 and (recent > 0).sum() >= 4:
            tags.append(("steady", "Steady build: up 4+ of the last 5 days", +10))
        if len(build) and build.sum() > 0 and build.max() >= 0.7 * build.sum() and len(allup) >= 3:
            after = allup[int(np.argmax(allup)) + 1:]
            if len(after) >= 2 and np.abs(after).max() < 0.15 * build.max():
                tags.append(("spike", "One-day spike: almost all of it came in one day and nothing since (could be one trader)", -15))
        # scheduled events right before expiry
        for ev, ds in SCHEDULED_EVENTS.items():
            who = EVENT_ASSETS.get(ev)
            if who and c["asset"] not in who:
                continue
            for x in ds:
                xd = date.fromisoformat(x)
                if 0 <= (c["expiry"] - xd).days <= cfg["event_after"]:
                    tags.append(("event", f"Expires {(c['expiry'] - xd).days} days after {ev} ({xd:%b %d}): could be hedging a known date", -10))
        # roll: front expiry about to expire and emptying out while this one fills
        exps = sorted(e for e in df[(df["asset"] == c["asset"]) & (df["date"] == last)]["expiry"].unique())
        if len(exps) >= 2 and c["expiry"] == exps[1] and (exps[0] - last).days <= cfg["roll_window"]:
            front = df[(df["asset"] == c["asset"]) & (df["expiry"] == exps[0]) & (df["cp"] == c["cp"])]
            f_now = front[front["date"] == last]["oi"].sum()
            back = [d for d in dates if didx[d] == max(0, didx[last] - 10)][0]
            f_then = front[front["date"] == back]["oi"].sum()
            if f_then > 0 and (f_then - f_now) > 0.3 * max(build.sum(), 1):
                tags.append(("roll", f"Roll season: the {exps[0]:%b} contracts are emptying out while this fills", -20))
        # calendar repeat: a similar chunk a quarter earlier
        bw = ASSETS[c["asset"]]["bin_pct"] / 100
        for o in chunks.values():
            if o is c or o["asset"] != c["asset"] or o["cp"] != c["cp"]:
                continue
            gap = didx.get(c["created"], 0) - didx.get(o["created"], 0)
            tenor_c = (c["expiry"] - c["created"]).days
            tenor_o = (o["expiry"] - o["created"]).days
            if cfg["repeat_days"][0] <= gap <= cfg["repeat_days"][1] and abs(o["m_center"] - c["m_center"]) <= 2 * bw \
                    and abs(tenor_c - tenor_o) <= 30:                      # same kind of position, rolled forward
                tags.append(("repeat", f"Repeats: a similar chunk opened {gap} trading days earlier ({o['id']}), looks like a routine hedger", -15))
                break
        # data gaps
        miss = [d for d in dates[-10:] if d not in asset_days.get(c["asset"], set())]
        if any(x[1] is None for x in s[-10:]) or miss:
            tags.append(("gap", "Data gap in the last 10 days: check the coverage table before trusting this", -10))
        elif any(x[2] for x in s[-10:]):
            tags.append(("estimated", "One of the last 10 days is estimated (missing from LSEG, filled with the average of the days around it); it was not used", 0))
        c["tags"] = tags
    # spreads and cross-market confirmation need every chunk tagged first
    live = [c for c in chunks.values() if c["state"] != "DONE"]
    for c in live:
        jumps = _jump_day(c)
        for o in live:
            if o is c or o["asset"] != c["asset"] or o["expiry"] != c["expiry"]:
                continue
            oj = _jump_day(o)
            if jumps and oj and jumps[0] == oj[0] and abs(jumps[1] - oj[1]) <= 0.15 * max(jumps[1], oj[1]):
                c["tags"].append(("spread", f"Moved with {o['id']} the same day by the same amount: probably one spread position", -5))
                break
        if c["state"] in ("NEW", "GROWING"):
            mates = sorted({o["asset"] for o in live if o["asset"] != c["asset"] and o["state"] in ("NEW", "GROWING")
                            and _risk_dir(o) == _risk_dir(c)})
            if mates:
                word = "risk-off" if _risk_dir(c) < 0 else "risk-on"
                c["tags"].append(("cross", f"Same {word} bet building in {', '.join(mates)}", +15))


def _jump_day(c):
    s = [(x[0], x[1]) for x in c["series"] if x[1] is not None and not x[2]]
    ds = [(c["created"], c.get("open_jump", 0.0))] + [(s[i][0], s[i][1] - s[i - 1][1]) for i in range(1, len(s))]
    d, j = max(ds, key=lambda t: t[1])
    return (d, j) if j > 0 else None


def buyer_hint(c, df):
    """While the chunk grew, did the option's price and implied vol rise (people paying up) or fall?"""
    sub = df[(df["asset"] == c["asset"]) & (df["cp"] == c["cp"]) & (df["expiry"] == c["expiry"]) & df["strike"].isin(c["strikes"])]
    g = sub.groupby("date")["iv"].mean().dropna()
    g = g[g.index >= c["created"]]
    if len(g) < 3:
        return "not enough days yet"
    ch = g.iloc[-1] - g.iloc[0]
    if ch > 0.003:
        return f"implied vol up {ch * 100:.1f} pts while it grew: someone paying up, likely buyers"
    if ch < -0.003:
        return f"implied vol down {abs(ch) * 100:.1f} pts while it grew: premium being sold, likely sellers"
    return "implied vol flat: can't tell buyers from sellers"


def score(c, df_last_share):
    s = _sizes(c)
    off = min(math.log(max(c["off_at_open"], 1)) / math.log(6), 1)
    g5 = 0.0
    if len(s) >= 2:
        base = s[max(0, len(s) - 6)]
        g5 = max(0.0, s[-1] / base - 1) if base else 0.0
    grow = min(g5 / 0.5, 1)
    dte = (c["expiry"] - c["asof"]).days
    dte_w = 1.0 if 45 <= dte <= 190 else 0.5
    size = min(df_last_share * 50, 1)
    pts = 30 * off + 25 * grow + 15 * size + 10 * dte_w + sum(p for _, _, p in c["tags"])
    return int(max(0, min(100, round(pts))))


# ----------------------------------------------------------------------------
# 7: output
# ----------------------------------------------------------------------------
def surface(df: pd.DataFrame, asset: str, d, chunks: dict, cfg=CFG):
    sub = df[(df["asset"] == asset) & (df["date"] == d) & df["in_grid"]]
    if sub.empty:
        return None
    exps = sorted(sub["expiry"].unique())
    nb = cfg["buckets"]
    buckets = list(range(-nb, nb + 1))
    bw = ASSETS[asset]["bin_pct"]
    out = {"expiries": [e.isoformat() for e in exps], "dte": [(e - d).days for e in exps],
           "buckets": [round(b * bw, 4) for b in buckets], "und": float(sub["und"].median())}
    for cp in ("C", "P"):
        grid = np.zeros((len(exps), len(buckets)))
        offg = np.zeros((len(exps), len(buckets)))
        s = sub[sub["cp"] == cp]
        for r in s[["expiry", "bucket", "oi", "off"]].itertuples(index=False):
            i, j = exps.index(r.expiry), int(r.bucket) + nb
            grid[i, j] += r.oi
            offg[i, j] = max(offg[i, j], r.off)
        out[cp] = grid.round(0).tolist()
        out["off" + cp] = offg.round(2).tolist()
    marks = []
    for c in chunks.values():
        if c["asset"] != asset or c["state"] == "DONE" or c["expiry"] not in exps:
            continue
        cs = sub[(sub["cp"] == c["cp"]) & (sub["expiry"] == c["expiry"]) & sub["strike"].isin(c["strikes"])]
        for b in sorted(set(int(x) for x in cs["bucket"].dropna())):
            marks.append({"chunk": c["id"], "cp": c["cp"], "i": exps.index(c["expiry"]), "j": b + nb})
    out["marks"] = marks
    return out


def storm_and_tide(chunks: dict, df: pd.DataFrame, mkt: pd.DataFrame, cfg=CFG):
    """Second layer: judge chunks against the market's own mood.
    - Storm: on days when a whole market is churning, a chunk only counts if its build stands out against
      every other contract that same day. Otherwise it's tagged storm noise and kept out of Focus.
    - Against the tide: the crowd leans one way (most new OI is puts, say) and this chunk builds the other way."""
    m = mkt.set_index(["asset", "date"])
    for c in chunks.values():
        grew = []                      # real days where this chunk was created or grew
        sizes = [(x[0], x[1], x[4]) for x in c["series"] if x[1] is not None and not x[2]]
        for i, (d, sz, st) in enumerate(sizes):
            if d == c["created"] or (i and sz > sizes[i - 1][1]):
                grew.append((d, st))
        # the days that define the chunk: the day it started and the day of its biggest add
        adds = [(sizes[i][1] - sizes[i - 1][1], sizes[i][0], sizes[i][2]) for i in range(1, len(sizes))]
        key_days = {c["created"]: next((st for d, _, st in sizes if d == c["created"]), None)}
        if adds:
            big = max(adds, key=lambda t: t[0])
            if big[0] > 0:
                key_days[big[1]] = big[2]
        storm_days = [(d, st) for d, st in key_days.items() if (c["asset"], d) in m.index and bool(m.loc[(c["asset"], d), "storm"])]
        c["storm_days"] = [d.isoformat() for d, _ in storm_days]
        if storm_days:
            zs = []
            for d, st in storm_days:
                r = m.loc[(c["asset"], d)]
                if st is not None and r["bmad"] and r["bmad"] == r["bmad"]:
                    zs.append((st - r["bmed"]) / r["bmad"])
            z = max(zs) if zs else None
            c["standout"] = z
            if z is not None and z >= cfg["standout_z"]:
                c["tags"].append(("standout", f"Stands out in a storm: {c['asset']} was churning, and this build was still {z:.1f} robust z above the rest of the market that day", +10))
            else:
                c["tags"].append(("stormnoise", f"Storm noise: started while all of {c['asset']} was churning, and it doesn't stand out from the rest of that day's moves", -10))
        leans = [float(m.loc[(c["asset"], d), "lean"]) for d, _ in grew if (c["asset"], d) in m.index
                 and m.loc[(c["asset"], d), "lean"] == m.loc[(c["asset"], d), "lean"]]
        c["lean"] = float(np.mean(leans)) if leans else None
        div = [d for d in sorted(key_days) if (c["asset"], d) in m.index and bool(m.loc[(c["asset"], d), "diverge"])
               and np.sign(m.loc[(c["asset"], d), "lean"]) == _risk_dir(c)]
        if div:
            c["tags"].append(("diverge", f"Built while {c['asset']}'s price was going the other way and new money leaned its way "
                                         f"({div[0]:%b %d}): positioning disagreeing with the tape", +10))
        agree = None if c["lean"] is None else c["lean"] * _risk_dir(c)
        if agree is not None and -cfg["tide"] < agree <= -cfg["crowd"]:
            c["tags"].append(("contrarian", f"Leans against the crowd: new money in {c['asset']} leaned {abs(c['lean']) * 100:.0f}% the other way "
                                            f"while it built. So far, chunks that disagree with the crowd have done better", +10))
        if agree is not None and agree >= cfg["crowd"]:
            c["tags"].append(("withcrowd", f"Goes with the crowd: new money in {c['asset']} leaned {abs(c['lean']) * 100:.0f}% the same way. "
                                           f"So far, chunks that agree with the crowd have done worse", -10))
        if c["lean"] is not None and c["lean"] * _risk_dir(c) <= -cfg["tide"]:
            crowd = "risk-on" if c["lean"] > 0 else "risk-off"
            c["tags"].append(("against", f"Against the tide: while it built, the crowd in {c['asset']} leaned {crowd} "
                                         f"({abs(c['lean']) * 100:.0f}% more new OI on that side), and this chunk bets the other way", +15))


# ----------------------------------------------------------------------------
# noise: shuffled copies of the data, and the Focus view
# ----------------------------------------------------------------------------
def shuffle_oi(df: pd.DataFrame, seed: int) -> pd.DataFrame:
    """Keep each contract's starting OI and its own set of daily changes, but put the changes in a random
    order. Real positioning (changes that cluster and persist) is destroyed; ordinary wiggle is kept.
    Whatever the engine still finds in this is noise."""
    rng = np.random.default_rng(seed)
    out = df.copy()
    real = out[out["est"] == 0].sort_values(["ric", "date"])
    new = np.empty(len(real))
    start = 0
    oi = real["oi"].to_numpy(dtype=float)
    for n in real.groupby("ric", sort=False).size().to_numpy():
        seg = oi[start:start + n]
        if n > 2:
            d = np.diff(seg)
            rng.shuffle(d)
            seg = np.maximum(seg[0] + np.concatenate([[0.0], np.cumsum(d)]), 0)
        new[start:start + n] = seg
        start += n
    out.loc[real.index, "oi"] = new
    return out.drop(columns=[c for c in ("bin_oi", "fair_bin", "off", "share", "d1", "oi_5", "oi_10", "sd", "gz", "g5", "g10", "build") if c in out])


def null_chunks(base: pd.DataFrame, cfg=CFG, runs=None):
    """Run the whole engine on shuffled copies. Returns one list per run of (first_day, last_day, series of
    (day, strength))."""
    out = []
    for r in range(runs if runs is not None else cfg["null_runs"]):
        sh = add_growth(add_fair(shuffle_oi(base, 1000 + r), cfg))
        ch, _ = follow(sh, cfg)
        out.append([[(x[0], x[3]) for x in c["series"] if x[3] is not None] for c in ch.values()])
    return out


def focus(chunks: dict, nulls, dates, cfg=CFG):
    """Decide what's worth showing, and how much.

    One strength cut from the whole history: the lowest cut where the expected number of noise chunks above it
    (from the shuffled runs) is at most fdr_q (10%) of the real chunks above it. A chunk is "notable" on every
    real day its strength is above the cut. A view window then shows the chunks that were notable on any day
    inside it, so calm stretches show little and busy stretches show more, without a fixed top-N."""
    real = {cid: strength(c) for cid, c in chunks.items()}
    noise = [[max((st for d, st in s), default=0.0) for s in run] for run in nulls]
    cuts = sorted({v for v in real.values() if v > 0})
    fdr_at = {}
    for t in cuts:
        n_real = sum(v >= t for v in real.values())
        n_noise = float(np.mean([sum(v >= t for v in run) for run in noise])) if noise else 0.0
        fdr_at[t] = min(1.0, n_noise / max(n_real, 1))
    cut = next((t for t in cuts if fdr_at[t] <= cfg["fdr_q"]), None)
    # q-value: the noise share you'd accept to include this chunk (monotone: a stronger chunk is never noisier)
    qv, run_min = {}, 1.0
    for t in sorted(cuts, reverse=True):
        run_min = min(run_min, fdr_at[t])
        qv[t] = run_min
    for c in chunks.values():
        c["noise_share"] = qv.get(real[c["id"]], 1.0)
        persist = [x[0] for x in c["series"] if cut is not None and x[3] is not None and x[3] >= cut]
        shock = [d for d, _ in c.get("shock_days", [])]
        c["notable_days"] = sorted(set(persist) | set(shock))
        c["notable_why"] = ("both" if persist and shock else "build" if persist else "shock" if shock else None)
    views = {}
    for w in cfg["windows"]:
        start = dates[-w] if w and w <= len(dates) else dates[0]
        active = [cid for cid, c in chunks.items() if any(x[0] >= start and x[1] is not None for x in c["series"])]
        shown = [cid for cid in active if any(d >= start for d in chunks[cid]["notable_days"])
                 and not any(tg[0] == "stormnoise" for tg in chunks[cid]["tags"])
                 and chunks[cid].get("peak_usd", 0) >= cfg["focus_min_usd"]]
        shown.sort(key=lambda k: -strength(chunks[k], start))
        views[str(w)] = {"start": start.isoformat(), "considered": len(active), "shown": shown}
    curve = [[round(t, 3), round(fdr_at[t], 3), sum(v >= t for v in real.values())] for t in cuts]
    return {"cut": cut, "q": cfg["fdr_q"], "views": views, "curve": curve,
            "noise_per_run": float(np.mean([len(r) for r in noise])) if noise else None, "runs": len(nulls)}


def prepare(rows: pd.DataFrame, cfg=CFG):
    base = prep(rows, cfg)
    df = add_growth(add_fair(base, cfg))
    return base, df


def run(rows: pd.DataFrame, cfg=CFG, demo=False, null_runs=None) -> dict:
    base, df = prepare(rows, cfg)
    chunks, events = follow(df, cfg)
    mkt = add_market(df, cfg)
    real_days = df[df["est"] == 0]
    last = max(real_days["date"])
    dates = sorted(real_days["date"].unique())
    for c in chunks.values():
        c["asof"] = last
    tag(chunks, df, cfg)
    storm_and_tide(chunks, df, mkt, cfg)
    nulls = null_chunks(base, cfg, null_runs)
    views = focus(chunks, nulls, dates, cfg)
    share_last = df[df["date"] == last].groupby(["asset", "cp", "expiry", "strike"])["share"].sum()
    out_chunks = {}
    for c in chunks.values():
        sh = float(sum(share_last.get((c["asset"], c["cp"], c["expiry"], k), 0) for k in c["strikes"]))
        s = _sizes(c)
        und = float(df[(df["asset"] == c["asset"]) & (df["date"] == last)]["und"].median()) if c["state"] != "DONE" else None
        a = ASSETS[c["asset"]]
        side = "puts" if c["cp"] == "P" else "calls"
        bull = c["cp"] == "C"
        last_move = max([x[0] for i, x in enumerate(c["series"]) if x[1] is not None and not x[2] and i
                         and c["series"][i - 1][1] is not None and x[1] != c["series"][i - 1][1]] or [c["created"]])
        out_chunks[c["id"]] = {
            "id": c["id"], "asset": c["asset"], "name": a["name"], "area": a["area"], "cp": c["cp"],
            "expiry": c["expiry"].isoformat(), "dte": (c["expiry"] - last).days,
            "strikes": c["strikes"], "m_center": round(c["m_center"] * 100, 2),
            "created": c["created"].isoformat(), "state": c["state"], "done_reason": c.get("done_reason"),
            "done_on": c["done_on"].isoformat() if c.get("done_on") else None, "last_move": last_move.isoformat(),
            "size": s[-1] if s else None, "peak": c["peak"],
            "notional": (s[-1] * notional(c["asset"], und)) if (s and und) else None,
            "g1": (s[-1] / s[-2] - 1) if len(s) >= 2 and s[-2] else None,
            "g5": (s[-1] / s[max(0, len(s) - 6)] - 1) if len(s) >= 2 and s[max(0, len(s) - 6)] else None,
            "series": [[x[0].isoformat(), x[1], x[2]] for x in c["series"]],
            "strength": round(strength(c), 2), "noise_share": round(c.get("noise_share", 1.0), 3),
            "notable_days": [d.isoformat() for d in c.get("notable_days", [])], "notable_why": c.get("notable_why"),
            "shock_days": [[d.isoformat(), v] for d, v in c.get("shock_days", [])],
            "why": c["why"], "off": round(c["off_at_open"], 2),
            "storm_days": c.get("storm_days", []), "lean": None if c.get("lean") is None else round(c["lean"], 3),
            "tags": [{"key": k, "text": t, "pts": p} for k, t, p in c["tags"]],
            "score": score(c, sh),
            "read": f"{'Bullish' if bull else 'Bearish'} {c['asset']} if these {side} were bought",
            "buyer_hint": buyer_hint(c, df),
            "news": "not checked yet",
            "idea": (f"If confirmed: sell a {'put' if bull else 'call'} credit spread on {a['proxy']} "
                     f"(collects premium, agrees with the chunk, loss capped). Exit when the chunk starts shrinking."),
        }
    evs = sorted(events, key=lambda e: (e["date"], {"DONE": 0, "SHRINKING": 1, "GROWING": 2, "NEW": 3}[e["type"]]), reverse=True)
    for e in evs:
        e["date"] = e["date"].isoformat()
    surfaces = {a: surface(df, a, max(real_days[real_days["asset"] == a]["date"]), chunks, cfg) for a in ASSETS if a in set(df["asset"])}
    market = {}
    for a, g in mkt.sort_values("date").groupby("asset"):
        market[a] = [[d.isoformat(), None if z != z else round(float(z), 2), None if l != l else round(float(l), 3),
                      None if r != r else round(float(r) * 100, 2), bool(v)]
                     for d, z, l, r, v in zip(g["date"], g["storm_z"], g["lean"], g["ret5"], g["diverge"])]
    est_days = sorted({(a, d.isoformat()) for a, d in df[df["est"] == 1][["asset", "date"]].drop_duplicates().itertuples(index=False)})
    return {"asof": last.isoformat(), "demo": demo, "cfg": cfg, "chunks": out_chunks, "events": evs, "surfaces": surfaces,
            "focus": views, "market": market, "est_days": [list(x) for x in est_days],
            "assets": {k: {"name": v["name"], "area": v["area"], "proxy": v["proxy"], "bin_pct": v["bin_pct"],
                           "test_only": bool(v.get("test_only"))} for k, v in ASSETS.items()},
            "_df": df, "_mkt": mkt, "_chunks": chunks, "_nulls": nulls}

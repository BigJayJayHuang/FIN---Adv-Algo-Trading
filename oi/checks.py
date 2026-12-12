#!/usr/bin/env python3
"""
Engine checks: does the machinery work? (Not "does the thesis hold" - that's research.py.)

    python3 checks.py            uses data/rows.csv.gz, writes data/checks.json

1. Plant-and-find: add fake builds of known size to the REAL data (spread over 5 days, then held), run the
   engine, and see how many it catches, how fast, and how many make the Focus view.
2. No look-ahead: run the engine on data cut off at an earlier day. Every chunk it had by then must match the
   full run exactly (same start day, same strikes, same sizes, same strength). If not, the backtest cheats.
3. Noise cut stability: the Focus cut is estimated from shuffled runs. Split the runs in half and compare cuts.
"""
from __future__ import annotations

import json
import os
import sys
import time

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import chunks as C  # noqa: E402

LEVELS = [0.005, 0.01, 0.02]             # planted size as a share of the market's total open interest
SHAPES = {"one day": 1, "over 5 days": 5}  # all at once (a whale) or built up over 5 days (footprints)
PER_LEVEL = 10


def plant(base: pd.DataFrame, level: float, n: int, seed: int, ramp: int = 5):
    """Return a copy of the prepped rows with n fake builds added, and the list of what was planted."""
    rng = np.random.default_rng(seed)
    df = base.copy()
    real = df[df["est"] == 0]
    days = {a: sorted(g["date"].unique()) for a, g in real.groupby("asset")}
    tot = real.groupby(["asset", "date"])["oi"].sum()
    used, plants = set(), []
    tries = 0
    while len(plants) < n and tries < 5000:
        tries += 1
        a = rng.choice(sorted(days))
        ds = days[a]
        if len(ds) < C.CFG["warmup"] + 20:
            continue
        s = int(rng.integers(C.CFG["warmup"] + 5, len(ds) - 12))
        d0 = ds[s]
        cand = real[(real["asset"] == a) & (real["date"] == d0) & real["in_grid"] & (real["bucket"].abs() <= 6) & (real["dte"] >= 40)]
        if cand.empty:
            continue
        r = cand.iloc[int(rng.integers(len(cand)))]
        key = (a, r["expiry"], r["cp"])
        if key in used:
            continue
        ks = sorted(real[(real["asset"] == a) & (real["expiry"] == r["expiry"]) & (real["cp"] == r["cp"]) & (real["date"] == d0)]["strike"])
        i = ks.index(r["strike"])
        strikes = ks[i:i + 2] if i + 1 < len(ks) else ks[i - 1:i + 1]
        size = level * float(tot[(a, d0)])
        used.add(key)
        plants.append({"asset": a, "expiry": r["expiry"], "cp": r["cp"], "strikes": strikes, "start": d0, "size": size})
        for j, d in enumerate(ds[s:]):
            add = size * min(j + 1, ramp) / ramp / len(strikes)
            m = (df["asset"] == a) & (df["expiry"] == r["expiry"]) & (df["cp"] == r["cp"]) & df["strike"].isin(strikes) & (df["date"] == d)
            df.loc[m, "oi"] = df.loc[m, "oi"] + round(add)
    return df, plants


def found(plants, chunks, cut, days):
    """Caught = a chunk covering the planted strikes started or grew by 30%+ of the planted size within 10 days.
    Notable = that chunk crossed the Focus bar (build strength over the cut, or a size shock) in those days."""
    res = []
    for p in plants:
        ds = days[p["asset"]]
        i0 = ds.index(p["start"])
        win = set(ds[i0: i0 + 11])
        best = None
        for c in chunks.values():
            if not (c["asset"] == p["asset"] and c["cp"] == p["cp"] and c["expiry"] == p["expiry"]
                    and min(c["strikes"]) <= max(p["strikes"]) and max(c["strikes"]) >= min(p["strikes"])):
                continue
            ser = [x for x in c["series"] if x[1] is not None and not x[2]]
            inwin = [x for x in ser if x[0] in win]
            if not inwin:
                continue
            before = [x[1] for x in ser if x[0] < p["start"]]
            grew = inwin[-1][1] - (before[-1] if before else 0) >= 0.3 * p["size"] or c["created"] in win
            if not grew:
                continue
            first = min(x[0] for x in inwin if c["created"] <= x[0])
            notable_days = [x[0] for x in inwin if (cut is not None and x[3] is not None and x[3] >= cut)]
            notable_days += [d for d, _ in c.get("shock_days", []) if d in win]
            cand = {"found": True, "days_to_find": ds.index(max(first, p["start"])) - i0,
                    "strength": max([x[3] for x in inwin if x[3] is not None] or [0]),
                    "notable": bool(notable_days),
                    "days_to_notable": (ds.index(min(notable_days)) - i0) if notable_days else None}
            if best is None or (cand["notable"], -cand["days_to_find"]) > (best["notable"], -best["days_to_find"]):
                best = cand
        res.append({"asset": p["asset"], "start": p["start"].isoformat(), **(best or {"found": False})})
    return res


def main():
    t0 = time.time()
    rows = pd.read_csv(os.path.join(HERE, "data", "rows.csv.gz"))
    base, df = C.prepare(rows)
    full, _ = C.follow(df)
    days = {a: sorted(g["date"].unique()) for a, g in df[df["est"] == 0].groupby("asset")}
    nulls = C.null_chunks(base)
    dates = sorted(df[df["est"] == 0]["date"].unique())
    C.tag(full, df)
    f = C.focus(full, nulls, dates)
    cut = f["cut"]
    out = {"cut": cut}
    print(f"full run: {len(full)} chunks, cut {cut}  [{time.time() - t0:.0f}s]", flush=True)

    # 3. cut stability: first half of the shuffled runs vs second half
    h = len(nulls) // 2
    f1, f2 = C.focus(full, nulls[:h], dates), C.focus(full, nulls[h:], dates)
    out["cut_stability"] = {"all_runs": cut, "first_half": f1["cut"], "second_half": f2["cut"],
                            "shown_all": len(f["views"]["0"]["shown"]), "shown_first_half": len(f1["views"]["0"]["shown"]),
                            "shown_second_half": len(f2["views"]["0"]["shown"])}
    print("cut stability", out["cut_stability"], flush=True)

    # 2. no look-ahead
    la = []
    for k in (35, 50):
        cutoff = dates[k]
        part = df[df["date"] <= cutoff]
        ch, _ = C.follow(part)
        bad = []
        for cid, c in ch.items():
            g = full.get(cid)
            if g is None or g["created"] != c["created"]:
                bad.append(cid)
                continue
            s1 = [(x[0], x[1], x[3]) for x in c["series"]]
            s2 = [(x[0], x[1], x[3]) for x in g["series"] if x[0] <= cutoff]
            if s1 != s2:
                bad.append(cid)
        la.append({"cutoff": cutoff.isoformat(), "chunks_by_then": len(ch), "mismatches": len(bad), "examples": bad[:5]})
        print("look-ahead", la[-1], flush=True)
    out["look_ahead"] = la

    # 1. plant and find
    plant_res = []
    for shape, ramp in SHAPES.items():
        for i, lv in enumerate(LEVELS):
            pdf, plants = plant(base, lv, PER_LEVEL, 7 + i, ramp)
            pdf = C.add_growth(C.add_fair(pdf))
            ch, _ = C.follow(pdf)
            r = found(plants, ch, cut, days)
            n = len(r)
            fd = [x for x in r if x["found"]]
            nt = [x for x in fd if x.get("notable")]
            plant_res.append({"shape": shape, "level_pct_of_market": lv * 100, "planted": n, "found": len(fd),
                              "notable": len(nt),
                              "median_days_to_find": float(np.median([x["days_to_find"] for x in fd])) if fd else None,
                              "median_days_to_notable": float(np.median([x["days_to_notable"] for x in nt])) if nt else None,
                              "details": r})
            print(f"plant {shape} {lv:.3f}: found {len(fd)}/{n}, notable {len(nt)}  [{time.time() - t0:.0f}s]", flush=True)
    out["planted"] = plant_res
    out["built"] = time.strftime("%Y-%m-%d %H:%M")
    with open(os.path.join(HERE, "data", "checks.json"), "w") as fh:
        json.dump(out, fh, default=str, indent=1)
    print(f"wrote data/checks.json  [{time.time() - t0:.0f}s]")


if __name__ == "__main__":
    main()

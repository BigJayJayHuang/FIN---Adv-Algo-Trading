#!/usr/bin/env python3
"""
Rows in, dashboard data out.

    python3 build.py --demo                          simulated data (demo_data.py)
    python3 build.py                                 real data: data/rows.csv.gz from fetch_oi.py --pull
    python3 build.py --rows data/rows.csv.gz,data/rows_nvda.csv.gz
                                                     several files at once (e.g. add the Nvidia case study)
    python3 build.py --rows data/rows_event_spring.csv.gz --out event_spring
                                                     a separate data set -> data/oi_event_spring.js/.json

Writes data/oi_data.js (what index.html reads), data/oi_data.json, and data/outcomes.csv (one row per chunk:
what happened after it - the training log). If data/checks.json exists (python3 checks.py), it's included.
"""
import argparse
import json
import os
import sys
import time

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import chunks  # noqa: E402
import gaps  # noqa: E402
import research  # noqa: E402
import flow  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--rows", default=os.path.join(HERE, "data", "rows.csv.gz"))
    ap.add_argument("--out", default=None, help="name for a separate data set (default: the main dashboard)")
    ap.add_argument("--null-runs", type=int, default=None, help="shuffled runs for the noise test (default 6)")
    a = ap.parse_args()
    t0 = time.time()
    if a.demo:
        import demo_data
        rows = demo_data.make()
    else:
        parts = []
        for p in [x.strip() for x in a.rows.split(",") if x.strip()]:
            if not os.path.exists(p):
                p = os.path.join(HERE, p)
            if not os.path.exists(p):
                sys.exit(f"No data at {p}. Run fetch_oi.py --pull first, or build.py --demo.")
            parts.append(pd.read_csv(p))
        rows = pd.concat(parts, ignore_index=True)
    print(f"{len(rows):,} rows, {rows['asset'].nunique()} markets, {rows['date'].nunique()} days")
    out = chunks.run(rows, demo=a.demo, null_runs=a.null_runs)
    print(f"engine done [{time.time() - t0:.0f}s]; running the tests ...", flush=True)
    cls = flow.classify(out["_chunks"], flow.add_iv(out["_df"]))
    for cid, (side, pts) in cls.items():
        c, oc = out["_chunks"][cid], out["chunks"][cid]
        oc["flow"], oc["flow_pts"] = side, pts
        bull = c["cp"] == "C"
        proxy = chunks.ASSETS[c["asset"]]["proxy"]
        if side == "quiet":
            t = ("quiet", f"Quiet build: open interest grew while these options got {abs(pts):.1f} vol pts cheaper than the rest of the market. So far quiet builds have been followed by moves their way", +10)
            oc["idea"] = (f"Quiet build, so trade WITH it: sell a {'put' if bull else 'call'} credit spread on {c['asset']} / {proxy} "
                          f"(collects premium, loss capped). Exit when the chunk starts shrinking.")
            oc["buyer_hint"] = f"quiet: vol eased {abs(pts):.1f} pts vs the market while it grew"
        elif side == "loud":
            t = ("loud", f"Loud build: someone paid up ({pts:.1f} vol pts over the market) while it grew. So far loud builds have gone the other way", -10)
            oc["idea"] = (f"Loud build, so lean AGAINST it: sell a {'call' if bull else 'put'} credit spread on {c['asset']} / {proxy} "
                          f"(collects the premium they're overpaying for, loss capped).")
            oc["buyer_hint"] = f"loud: someone paid up, vol {pts:.1f} pts over the market while it grew"
        else:
            t = None
            oc["idea"] = "Unclear who's behind it (vol barely moved vs the market): watch, no trade yet."
            oc["buyer_hint"] = "unclear: vol barely moved vs the market while it grew" if pts is not None else "not enough price data"
        if t:
            c["tags"].append(t)
            oc["tags"].append({"key": t[0], "text": t[1], "pts": t[2]})
            oc["score"] = int(max(0, min(100, oc["score"] + t[2])))
    # Kalshi cross-check (optional: needs data/kalshi from kalshi_probe.py). A warning light, not an early signal:
    # chunks whose linked prediction markets moved the other way in the 5 days before have mostly been wrong.
    kpath = os.path.join(HERE, "data", "kalshi", "daily.csv")
    if os.path.exists(kpath):
        import kalshi_chain as K
        km, kd = K.load(os.path.join(HERE, "data", "kalshi"))
        kidx = K.build_indexes(km, kd)
        real_days = sorted(set(out["_df"][out["_df"]["est"] == 0]["date"]))
        KZ = K.zscores(K.deltas_on(kidx, real_days))
        n_k = 0
        for cid, c in out["_chunks"].items():
            dirn = 1 if c["cp"] == "C" else -1
            v = K.priced_in(c["asset"], dirn, c["created"], KZ, real_days)
            oc = out["chunks"][cid]
            oc["kalshi"] = None if v is None else round(v, 2)
            if v is None:
                continue
            names = [K.CHAIN[k][0] for k in K.linked(c["asset"]) if k in KZ]
            if v >= K.AGREE_Z:
                t = ("kalshi_with", f"Kalshi agrees: the linked prediction markets ({'; '.join(names[:2])}) moved this chunk's way in the 5 days before it appeared", +5)
            elif v <= -K.AGREE_Z:
                t = ("kalshi_against", f"Kalshi disagrees: the linked prediction markets ({'; '.join(names[:2])}) moved the other way in the 5 days before it appeared. So far chunks like this were wrong about 2 times in 3", -10)
            else:
                continue
            n_k += 1
            c["tags"].append(t)
            oc["tags"].append({"key": t[0], "text": t[1], "pts": t[2]})
            oc["score"] = int(max(0, min(100, oc["score"] + t[2])))
        out["kalshi"] = {"indexes": {k: K.CHAIN[k][0] for k in kidx}, "flagged": n_k, "last": str(max(max(s.index) for s in kidx.values()))}
        print(f"Kalshi cross-check: {n_k} chunks flagged", flush=True)
    res, od = research.run_all(out, cls)
    od["flow"] = od["id"].map(lambda i: cls.get(i, ("unclear", None))[0])
    out["research"] = res
    out["coverage"] = gaps.report(rows)
    ck = os.path.join(HERE, "data", "checks.json")
    if os.path.exists(ck) and not a.out:
        with open(ck) as fh:
            out["checks"] = json.load(fh)
    out["built"] = time.strftime("%Y-%m-%d %H:%M")
    for k in [k for k in out if k.startswith("_")]:
        out.pop(k)
    os.makedirs(os.path.join(HERE, "data"), exist_ok=True)
    stem = "oi_data" if not a.out else f"oi_{a.out}"
    blob = json.dumps(out, separators=(",", ":"), default=str)
    with open(os.path.join(HERE, "data", f"{stem}.json"), "w") as f:
        f.write(blob)
    with open(os.path.join(HERE, "data", f"{stem}.js"), "w") as f:
        f.write("window.OI = " + blob + ";\n")
    od.to_csv(os.path.join(HERE, "data", "outcomes.csv" if not a.out else f"outcomes_{a.out}.csv"), index=False)
    live = [c for c in out["chunks"].values() if c["state"] != "DONE"]
    shown = out["focus"]["views"]
    print(f"{len(out['chunks'])} chunks ({len(live)} live), {len(out['events'])} events, as of {out['asof']}; "
          f"Focus shows {len(shown['10']['shown'])} (10d) / {len(shown['30']['shown'])} (30d) / "
          f"{len(shown['0']['shown'])} (all)  [{time.time() - t0:.0f}s]")
    print(f"wrote data/{stem}.js" + (" - open index.html" if not a.out else f" - open index.html?data={a.out}"))


if __name__ == "__main__":
    main()

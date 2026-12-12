"""
Extra LSEG pulls, run through fetch_oi.py (same session, same rate-limit handling):

  discover        every option series LSEG lists on a market's futures, grouped by expiry, so we can see
                  which are monthly vs weekly before trusting the monthly filter
  probe_expired   options that already expired get different codes in LSEG. This tries the known spellings
                  and LSEG search on one past date and prints exactly what worked
  pull_expired    history for expired options in a past window (for the March-April oil events, and to fill
                  the front months our backfill missed)
  pull_equity     a stock's own options (Nvidia case study)

Nothing here guesses data: a code that doesn't exist comes back empty and is reported as such.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import time

import numpy as np
import pandas as pd

import fetch_oi as F
from assets import ASSETS, ROW_COLUMNS, expiry_ok

MONTHS = F.MONTHS


def _search(ld, flt, top=5000, select="RIC,StrikePrice,ExpiryDate,CallPutOption,UnderlyingQuoteRIC", query=None):
    from lseg.data import discovery
    out, errs = None, []
    views = [getattr(discovery.Views, v) for v in ("DERIVATIVE_QUOTES", "SEARCH_ALL") if hasattr(discovery.Views, v)]
    for view in views:
        kw = {"view": view, "top": top, "select": select}
        if flt:
            kw["filter"] = flt
        if query:
            kw["query"] = query
        df, err = F.attempt(discovery.search, **kw)
        if err:
            errs.append(f"[{view}] {flt or query}: {err}")
            continue
        if df is not None and len(df):
            return df, f"[{view}] {flt or query}", errs
        errs.append(f"[{view}] {flt or query}: empty")
    return out, None, errs


def _opts_from_search(df):
    out = pd.DataFrame({"ric": df.get("RIC"), "strike": pd.to_numeric(df.get("StrikePrice"), errors="coerce"),
                        "expiry": pd.to_datetime(df.get("ExpiryDate"), errors="coerce"),
                        "cp": df["CallPutOption"].astype(str).str.strip().str[0].str.upper() if "CallPutOption" in df else None})
    return out[out["cp"].isin(["C", "P"])].dropna(subset=["ric", "strike", "expiry"])


# ----------------------------------------------------------------------------
# discover
# ----------------------------------------------------------------------------
def discover(ld, keys):
    today = pd.Timestamp(dt.date.today())
    report = {}
    for k in keys:
        a = ASSETS[k]
        print(f"\n== {k} ({a['name']})")
        futs, how, _ = F.futures_list(ld, a["lseg_root"])
        futs = futs[(futs["expiry"] >= today) & (futs["expiry"] <= today + pd.Timedelta(days=F.MAX_DTE + 60))].head(3)
        rep = {"futures": list(futs["ric"]), "series": {}}
        master, err = F.attempt(ld.get_data, universe=f"0#{a['lseg_root']}+", fields=["DSPLY_NAME"])
        master = F.flat(master)
        if master is not None and len(master):
            subs = list(F.col(master, "Instrument").astype(str))
            rep["master_chain"] = subs[:60]
            print(f"   master chain 0#{a['lseg_root']}+ lists {len(subs)}: {', '.join(subs[:12])}{' ...' if len(subs) > 12 else ''}")
        for f in futs.itertuples():
            bare = f.ric.lstrip("/")
            df, how2, errs = _search(ld, f"UnderlyingQuoteRIC eq '{bare}'")
            if df is None:
                print(f"   {f.ric}: search found nothing ({errs[:1]})")
                continue
            o = _opts_from_search(df)
            g = o.groupby(o["expiry"].dt.date).agg(n=("ric", "size"), sample=("ric", "first")).reset_index()
            print(f"   {f.ric}: {len(o)} options in {len(g)} expiries via {how2}")
            for r in g.itertuples():
                std = expiry_ok(k, r.expiry)
                print(f"      {r.expiry} {r.expiry:%a}  {r.n:5d} contracts  {'monthly/quarterly' if std else 'weekly (left out)'}  e.g. {r.sample}")
                rep["series"].setdefault(f.ric, []).append({"expiry": str(r.expiry), "n": int(r.n), "standard": std, "sample": r.sample})
        report[k] = rep
    path = os.path.join(F.DATA, "discover_report.json")
    with open(path, "w") as fh:
        json.dump(report, fh, indent=1, default=str)
    print(f"\nWrote {path}. Paste the lines above (or send the file) and I'll confirm the monthly filter.")


# ----------------------------------------------------------------------------
# expired contracts
# ----------------------------------------------------------------------------
def _front_month(when: dt.date, k: str, skip=1):
    """The futures month that was the active one around `when` (crude: the 2nd listed month; others: next)."""
    y, m = when.year, when.month + skip
    while m > 12:
        y, m = y + 1, m - 12
    if ASSETS[k].get("lseg_root") in ("ES", "NQ", "TY"):          # quarterly
        while m not in (3, 6, 9, 12):
            m += 1
            if m > 12:
                y, m = y + 1, 1
    return y, m


def expired_future_codes(root, y, m):
    c, y1, y2, dec = MONTHS[m - 1], str(y)[-1], str(y)[-2:], str(y)[-2]
    return [f"{root}{c}{y1}^{dec}", f"{root}{c}{y2}^{dec}", f"/{root}{c}{y2}^{dec}", f"{root}{c}{y2}", f"/{root}{c}{y2}", f"{root}{c}{y1}"]


def _find_expired_future(ld, root, y, m, start, end):
    tried = []
    for code in expired_future_codes(root, y, m):
        h, errs = F.history(ld, [code], start, end, fields=["SETTLE", "TRDPRC_1"])
        ok = len(h) and pd.to_numeric(h.get("SETTLE", pd.Series(dtype=float)), errors="coerce").notna().any()
        tried.append((code, bool(ok), errs[:1]))
        if ok:
            return code, h, tried
    return None, None, tried


def probe_expired(ld, keys, when):
    when = dt.date.fromisoformat(when)
    start, end = (when - dt.timedelta(days=21)).isoformat(), (when + dt.timedelta(days=7)).isoformat()
    report = {}
    for k in keys:
        a = ASSETS[k]
        root = a["lseg_root"]
        y, m = _front_month(when, k)
        print(f"\n== {k}: the {MONTHS[m - 1]}{y} future, around {when}")
        code, h, tried = _find_expired_future(ld, root, y, m, start, end)
        for c, ok, e in tried:
            print(f"   future {c:14s} {'HAS HISTORY' if ok else 'no'} {'' if ok else e}")
        rep = {"future": code, "future_tries": tried}
        if not code:
            report[k] = rep
            continue
        px = float(pd.to_numeric(h["SETTLE"], errors="coerce").dropna().iloc[-1])
        bare = code.lstrip("/")
        found = None
        for flt in (f"UnderlyingQuoteRIC eq '{bare}'", f"UnderlyingQuoteRIC eq '{code}'"):
            df, how, errs = _search(ld, flt)
            print(f"   options search {flt}: {'found ' + str(len(df)) if df is not None else 'nothing'} {'' if df is not None else errs[:1]}")
            if df is not None:
                found = _opts_from_search(df)
                break
        if found is None or not len(found):
            q = f"{a['name']} option {when:%b %Y}"
            df, how, errs = _search(ld, None, query=q)
            print(f"   options search by text '{q}': {'found ' + str(len(df)) if df is not None else 'nothing'}")
            if df is not None:
                found = _opts_from_search(df)
        if found is not None and len(found):
            near = found.iloc[(found["strike"] - px).abs().argsort()[:6]]
            print(f"   nearest-the-money codes: {', '.join(near['ric'].astype(str))}")
            oh, oerrs = F.history(ld, list(near["ric"]), start, end)
            n_oi = int(pd.to_numeric(oh.get("OPINT_1", pd.Series(dtype=float)), errors="coerce").notna().sum()) if len(oh) else 0
            print(f"   their history: {len(oh)} rows, open interest on {n_oi} of them {'' if len(oh) else oerrs[:1]}")
            rep.update({"options_found": len(found), "sample": list(near["ric"].astype(str)), "history_rows": len(oh), "oi_values": n_oi})
        report[k] = rep
    path = os.path.join(F.DATA, "probe_expired.json")
    with open(path, "w") as fh:
        json.dump(report, fh, indent=1, default=str)
    print(f"\nWrote {path}. Paste the output and I'll lock in the expired-code format.")


def pull_expired(ld, keys, start, end, out_name):
    if not (start and end):
        raise SystemExit("--pull-expired needs --start and --end")
    s, e = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    raw_dir = os.path.join(F.DATA, f"raw_{out_name}")
    os.makedirs(raw_dir, exist_ok=True)
    for k in keys:
        a = ASSETS[k]
        t0 = time.time()
        frames = []
        seen_months = set()
        d = s
        while d <= e + dt.timedelta(days=150):
            for skip in (1, 2, 3):
                y, m = _front_month(d, k, skip)
                if (y, m) in seen_months:
                    continue
                seen_months.add((y, m))
                code, h, _ = _find_expired_future(ld, a["lseg_root"], y, m, start, end)
                if not code:
                    continue
                und = dict(zip(h["date"], pd.to_numeric(h["SETTLE"], errors="coerce")))
                px = np.nanmedian(list(und.values()))
                df, _, _ = _search(ld, f"UnderlyingQuoteRIC eq '{code.lstrip('/')}'")
                if df is None:
                    continue
                o = _opts_from_search(df)
                o = o[(o["expiry"].dt.date >= s) & ((o["expiry"].dt.date - e).map(lambda x: x.days) <= F.MAX_DTE)]
                o = o[(o["strike"] - px).abs() <= px * a["bin_pct"] / 100 * 12]
                if a.get("expiry_rule"):
                    o = o[o["expiry"].map(lambda x: expiry_ok(k, x.date()))]
                if not len(o):
                    continue
                hist, _ = F.history(ld, list(o["ric"]), start, end)
                if not len(hist):
                    continue
                mm = hist.merge(o, on="ric", how="left")
                frames.append(pd.DataFrame({
                    "date": mm["date"].astype(str), "asset": k, "ric": mm["ric"],
                    "expiry": pd.to_datetime(mm["expiry"]).dt.date.astype(str), "strike": mm["strike"], "cp": mm["cp"],
                    "oi": pd.to_numeric(mm.get("OPINT_1"), errors="coerce"),
                    "settle": pd.to_numeric(mm.get("SETTLE"), errors="coerce"),
                    "iv": pd.to_numeric(mm.get("IMP_VOLT"), errors="coerce") / 100 if "IMP_VOLT" in mm else np.nan,
                    "volume": pd.to_numeric(mm.get("ACVOL_UNS"), errors="coerce") if "ACVOL_UNS" in mm else np.nan,
                    "und": [und.get(x) for x in mm["date"]], "est": 0,
                })[ROW_COLUMNS])
                print(f"   {k} {MONTHS[m - 1]}{y} ({code}): {len(o)} options, {len(hist)} history rows")
            d += dt.timedelta(days=30)
        if frames:
            rows = pd.concat(frames, ignore_index=True).dropna(subset=["oi", "und"])
            rows.to_csv(os.path.join(raw_dir, f"{k}.csv.gz"), index=False)
            print(f"{k}: {len(rows):,} rows  [{time.time() - t0:.0f}s]")
        else:
            print(f"{k}: nothing came back. Run --probe-expired first and paste me the output.")
    parts = [pd.read_csv(os.path.join(raw_dir, f)) for f in sorted(os.listdir(raw_dir)) if f.endswith(".csv.gz")]
    if parts:
        allrows = pd.concat(parts, ignore_index=True)
        path = os.path.join(F.DATA, f"rows_{out_name}.csv.gz")
        allrows.to_csv(path, index=False)
        print(f"\nWrote {path}: {len(allrows):,} rows. Next: python3 build.py --rows {os.path.relpath(path, F.HERE)} --out {out_name}")


# ----------------------------------------------------------------------------
# a stock's own options (Nvidia case study)
# ----------------------------------------------------------------------------
def pull_equity(ld, k, start, end, raw_dir):
    a = ASSETS[k]
    t0 = time.time()
    h, errs = F.history(ld, [a["lseg_root"]], start.isoformat(), end.isoformat(), fields=["TRDPRC_1"])
    if not len(h):
        print(f"{k}: no stock price history for {a['lseg_root']} {errs[:1]}")
        return
    und = dict(zip(h["date"], pd.to_numeric(h["TRDPRC_1"], errors="coerce")))
    px = np.nanmedian(list(und.values()))
    ch, err = F.attempt(ld.get_data, universe=a["opt_chain"], fields=["STRIKE_PRC", "EXPIR_DATE", "PUTCALLIND"])
    ch = F.flat(ch)
    if err or ch is None or not len(ch):
        print(f"{k}: option chain {a['opt_chain']} came back empty ({err})")
        return
    o = pd.DataFrame({"ric": F.col(ch, "Instrument"), "strike": pd.to_numeric(F.col(ch, "STRIKE_PRC"), errors="coerce"),
                      "expiry": pd.to_datetime(F.col(ch, "EXPIR_DATE"), errors="coerce"),
                      "cp": F.col(ch, "PUTCALLIND").astype(str).str.strip().str[0].str.upper()})
    o = o.dropna(subset=["ric", "strike", "expiry"])
    o = o[o["cp"].isin(["C", "P"]) & ~o["ric"].astype(str).str.startswith("0#")]
    o = o[o["expiry"].map(lambda x: expiry_ok(k, x.date()) and 0 <= (x.date() - end).days <= 120)]
    o = o[(o["strike"] - px).abs() <= px * 0.30]
    print(f"{k}: {len(o)} monthly options within 30% of ${px:.0f}; pulling history ...")
    hist, herrs = F.history(ld, list(o["ric"]), start.isoformat(), end.isoformat())
    if not len(hist):
        print(f"{k}: option history came back empty {herrs[:1]}")
        return
    mm = hist.merge(o, on="ric", how="left")
    rows = pd.DataFrame({
        "date": mm["date"].astype(str), "asset": k, "ric": mm["ric"],
        "expiry": pd.to_datetime(mm["expiry"]).dt.date.astype(str), "strike": mm["strike"], "cp": mm["cp"],
        "oi": pd.to_numeric(mm.get("OPINT_1"), errors="coerce"),
        "settle": pd.to_numeric(mm.get("SETTLE"), errors="coerce").fillna(pd.to_numeric(mm.get("TRDPRC_1"), errors="coerce")),
        "iv": pd.to_numeric(mm.get("IMP_VOLT"), errors="coerce") / 100 if "IMP_VOLT" in mm else np.nan,
        "volume": pd.to_numeric(mm.get("ACVOL_UNS"), errors="coerce") if "ACVOL_UNS" in mm else np.nan,
        "und": [und.get(x) for x in mm["date"]], "est": 0,
    })[ROW_COLUMNS].dropna(subset=["oi", "und"])
    rows.to_csv(os.path.join(raw_dir, f"{k}.csv.gz"), index=False)
    print(f"{k}: {len(rows):,} rows, {rows['date'].nunique()} days  [{time.time() - t0:.0f}s]")

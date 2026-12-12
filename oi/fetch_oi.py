#!/usr/bin/env python3
"""
LSEG -> standard rows (assets.py). Run on the Mac with LSEG Workspace open and signed in,
same setup as the homework fetchers (ld.open_session()).

    python3 fetch_oi.py --probe                  practice run: what LSEG gives us for each market
    python3 fetch_oi.py --probe --assets CL,GC   just a few
    python3 fetch_oi.py --pull                   real pull -> data/rows.csv.gz (then: python3 build.py)
    python3 fetch_oi.py --pull --days 60         how much open-interest history to backfill
    python3 fetch_oi.py --discover --assets ES   every option series LSEG lists on ES futures (monthlies?)
    python3 fetch_oi.py --probe-expired --assets CL --start 2026-03-23
                                                 find the codes for options that already expired
    python3 fetch_oi.py --pull-expired --assets CL,ES --start 2026-02-23 --end 2026-04-30 --out event_spring
                                                 history for expired options -> data/rows_event_spring.csv.gz
    python3 fetch_oi.py --pull --assets NVDA --out nvda
                                                 Nvidia's own options (case study, separate data set)

Why a probe first: futures options are coded differently from the stock options in HW1-3, and
the code LSEG uses for a market is not always the exchange's (10-year = TY, SOFR = SRA, yen = JY).
The probe tries every way we know to list a market's futures and options, checks which fields
actually come back (open interest especially), and checks the daily history for missing days.
It writes data/probe_report.json and prints a summary. Nothing here invents data: a code that
doesn't exist just comes back empty and is reported as such.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import traceback
import warnings

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from assets import ASSETS, MAIN_ASSETS, ROW_COLUMNS, expiry_ok  # noqa: E402

warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning)
DATA = os.path.join(HERE, "data")
MONTHS = "FGHJKMNQUVXZ"
SNAP_FIELDS = ["OPINT_1", "OPEN_INT", "SETTLE", "TRDPRC_1", "CF_LAST", "IMP_VOLT", "ACVOL_1",
               "STRIKE_PRC", "EXPIR_DATE", "PUTCALLIND", "UNDERLYING"]
HIST_FIELDS = ["OPINT_1", "SETTLE", "TRDPRC_1", "IMP_VOLT", "ACVOL_UNS"]
MAX_DTE = 190


# ----------------------------------------------------------------------------
# small helpers
# ----------------------------------------------------------------------------
RATE_WAITS = (30, 60, 120, 240)       # seconds to wait when LSEG says "Too many requests"


def attempt(fn, *a, **k):
    """Call LSEG once. If it says we're asking too fast, wait and try again (up to ~7 min total)."""
    for wait in RATE_WAITS + (None,):
        try:
            return fn(*a, **k), None
        except Exception as e:                                       # noqa: BLE001
            msg = f"{type(e).__name__}: {str(e)[:200]}"
            if wait is None or "too many requests" not in msg.lower():
                return None, msg
            print(f"      LSEG says too many requests; waiting {wait}s and trying again ...", flush=True)
            time.sleep(wait)


def flat(df):
    """LSEG sometimes returns MultiIndex columns (ric, field); flatten to field names."""
    if df is None or len(df) == 0:
        return df
    if isinstance(df.columns, pd.MultiIndex):
        df = df.copy()
        df.columns = ["|".join(str(x) for x in c) for c in df.columns]
    return df


def nonnull_fields(df, fields):
    if df is None or len(df) == 0:
        return {}
    out = {}
    for f in fields:
        cols = [c for c in df.columns if str(c).split("|")[-1].upper() == f]
        if cols:
            out[f] = int(pd.concat([pd.to_numeric(df[c], errors="coerce") if f not in ("EXPIR_DATE", "PUTCALLIND", "UNDERLYING") else df[c]
                                    for c in cols]).notna().sum())
    return out


def col(df, name):
    for c in df.columns:
        if str(c).split("|")[-1].upper() == name.upper():
            return df[c]
    return None


# ----------------------------------------------------------------------------
# listing futures and options - several ways, the probe reports which work
# ----------------------------------------------------------------------------
def futures_list(ld, root):
    """Outright futures for a root, nearest first. Returns (DataFrame[ric, expiry, price], method, errors)."""
    errs = []
    for chain in (f"0#{root}:", f"0#{root}+", f"0#{root}"):
        df, err = attempt(ld.get_data, universe=chain, fields=["EXPIR_DATE", "CF_LAST", "SETTLE", "TRDPRC_1"])
        if err:
            errs.append(f"{chain}: {err}")
            continue
        df = flat(df)
        if df is None or len(df) == 0:
            errs.append(f"{chain}: empty")
            continue
        ric = col(df, "Instrument")
        exp = pd.to_datetime(col(df, "EXPIR_DATE"), errors="coerce") if col(df, "EXPIR_DATE") is not None else None
        px = None
        for f in ("SETTLE", "CF_LAST", "TRDPRC_1"):
            s = col(df, f)
            if s is not None and pd.to_numeric(s, errors="coerce").notna().any():
                px = pd.to_numeric(s, errors="coerce")
                break
        out = pd.DataFrame({"ric": ric, "expiry": exp, "price": px})
        # LSEG lists them as "/ESZ26" (slash + 2-digit year); keep the code exactly as LSEG gave it
        out = out[out["ric"].astype(str).str.match(rf"^/?{root}[{MONTHS}]\d{{1,2}}$")].dropna(subset=["expiry"])
        if len(out):
            return out.sort_values("expiry").reset_index(drop=True), chain, errs
        errs.append(f"{chain}: no outright contracts in the result")
    return pd.DataFrame(columns=["ric", "expiry", "price"]), None, errs


def options_by_search(ld, fut_ric):
    """Options on one futures contract via LSEG search. Tries a few field spellings."""
    errs = []
    try:
        from lseg.data import discovery
    except Exception as e:                                           # noqa: BLE001
        return None, None, [f"no lseg.data.discovery: {e}"]
    views = [getattr(discovery.Views, v) for v in ("DERIVATIVE_QUOTES", "SEARCH_ALL") if hasattr(discovery.Views, v)]
    bare = fut_ric.lstrip("/")          # search stores the underlying as "CLF27", without the slash
    filters = [f"UnderlyingQuoteRIC eq '{bare}'", f"UnderlyingQuoteRIC eq '{fut_ric}'", f"UnderlyingRIC eq '{bare}'"]
    for view in views:
        for flt in filters:
            df, err = attempt(discovery.search, view=view, filter=flt, top=5000,
                              select="RIC,StrikePrice,ExpiryDate,CallPutOption,UnderlyingQuoteRIC")
            if err:
                errs.append(f"search[{view}] {flt}: {err}")
                continue
            if df is None or len(df) == 0:
                errs.append(f"search[{view}] {flt}: empty")
                continue
            out = pd.DataFrame({"ric": df.get("RIC"), "strike": pd.to_numeric(df.get("StrikePrice"), errors="coerce"),
                                "expiry": pd.to_datetime(df.get("ExpiryDate"), errors="coerce"),
                                "cp": df["CallPutOption"].astype(str).str.strip().str[0].str.upper() if "CallPutOption" in df else None})
            out = out[out["cp"].isin(["C", "P"])]
            out = out.dropna(subset=["ric", "strike", "expiry"])
            if len(out):
                return out, f"search {flt}", errs
    return None, None, errs


def options_by_chain(ld, fut_ric, root):
    """Options on one futures contract via chain codes (e.g. 0#ESZ6+)."""
    errs = []
    base = fut_ric.split(".")[0]
    bare = base.lstrip("/")
    for chain in (f"0#{base}+", f"0#/{bare}+", f"0#{bare}+"):
        df, err = attempt(ld.get_data, universe=chain, fields=["STRIKE_PRC", "EXPIR_DATE", "PUTCALLIND", "OPINT_1"])
        if err:
            errs.append(f"{chain}: {err}")
            continue
        df = flat(df)
        if df is None or len(df) == 0 or col(df, "STRIKE_PRC") is None:
            errs.append(f"{chain}: empty")
            continue
        out = pd.DataFrame({"ric": col(df, "Instrument"), "strike": pd.to_numeric(col(df, "STRIKE_PRC"), errors="coerce"),
                            "expiry": pd.to_datetime(col(df, "EXPIR_DATE"), errors="coerce"),
                            "cp": col(df, "PUTCALLIND").astype(str).str.strip().str[0].str.upper() if col(df, "PUTCALLIND") is not None else None})
        out = out.dropna(subset=["ric", "strike"])
        out = out[out["cp"].isin(["C", "P"]) & ~out["ric"].astype(str).str.startswith("0#")]   # drop sub-chains
        if len(out):
            return out, f"chain {chain}", errs
        errs.append(f"{chain}: no strikes")
    return None, None, errs


def options_by_master(ld, opt_root, today):
    """0#SRA+ lists one option chain per expiry month (0#/SRAF27+, 0#/SRAG27+ ...). Read the ones
    expiring in the next ~6 months; each option carries its own underlying future (UNDERLYING)."""
    errs = []
    df, err = attempt(ld.get_data, universe=f"0#{opt_root}+", fields=["DSPLY_NAME"])
    df = flat(df)
    if err or df is None or not len(df):
        return None, None, [f"0#{opt_root}+: {err or 'empty'}"]
    subs = []
    for s in col(df, "Instrument").astype(str):
        m = re.match(rf"^0#/?{opt_root}([{MONTHS}])(\d{{1,2}})\+$", s)
        if not m:
            continue
        yy = int(m.group(2))
        when = pd.Timestamp(2000 + yy if yy >= 10 else 2020 + yy, MONTHS.index(m.group(1)) + 1, 15)
        if -31 <= (when - today).days <= MAX_DTE + 31:
            subs.append(s)
    frames = []
    for s in subs:
        d2, e2 = attempt(ld.get_data, universe=s, fields=["STRIKE_PRC", "EXPIR_DATE", "PUTCALLIND", "UNDERLYING"])
        d2 = flat(d2)
        if e2 or d2 is None or not len(d2) or col(d2, "STRIKE_PRC") is None:
            errs.append(f"{s}: {e2 or 'empty'}")
            continue
        und = col(d2, "UNDERLYING")
        out = pd.DataFrame({"ric": col(d2, "Instrument"), "strike": pd.to_numeric(col(d2, "STRIKE_PRC"), errors="coerce"),
                            "expiry": pd.to_datetime(col(d2, "EXPIR_DATE"), errors="coerce"),
                            "cp": col(d2, "PUTCALLIND").astype(str).str.strip().str[0].str.upper(),
                            "fut": und.astype(str).str.strip() if und is not None else None})
        out = out.dropna(subset=["ric", "strike"])
        out = out[out["cp"].isin(["C", "P"]) & ~out["ric"].astype(str).str.startswith("0#")]
        frames.append(out)
    if not frames:
        return None, None, errs
    return pd.concat(frames, ignore_index=True), f"master chain 0#{opt_root}+ ({len(subs)} expiries)", errs


def attach_future(opts, futs):
    """If an option didn't say which future it's on, use the first future expiring on/after it."""
    if "fut" not in opts or opts["fut"].isna().all() or (opts["fut"].astype(str).isin(["", "nan", "<NA>", "None"])).all():
        fs = futs.sort_values("expiry")
        opts["fut"] = [next((r for r, e in zip(fs["ric"], fs["expiry"]) if e >= x), None) if x == x else None
                       for x in opts["expiry"]]
    return opts


def list_options(ld, fut_ric, root, prefer=None):
    order = [options_by_chain, options_by_search] if prefer != "search" else [options_by_search, options_by_chain]
    errs = []
    for fn in order:
        out, how, e = fn(ld, fut_ric) if fn is options_by_search else fn(ld, fut_ric, root)
        errs += e
        if out is not None:
            return out, how, errs
    return None, None, errs


def history(ld, rics, start, end, fields=HIST_FIELDS, batch=40):
    """Daily history for many RICs -> long DataFrame[ric, date, field...].

    Chains list codes with a leading "/" (LSEG's delayed-quote prefix, e.g. /CL25A27), but the
    history service only knows the plain code (CL25A27). We ask with the plain code and hand the
    rows back under the code we were given, so everything downstream still lines up."""
    asked = list(dict.fromkeys(rics))         # no duplicate codes (they break the reshape below)
    back = {r.lstrip("/"): r for r in asked}
    out, errs = _history_raw(ld, list(back), start, end, fields, batch)
    if not len(out) and any(r.startswith("/") for r in asked):      # plain codes failed: try them as given
        out, errs2 = _history_raw(ld, asked, start, end, fields, batch)
        errs += errs2
        back = {r: r for r in asked}
    if len(out):
        out["ric"] = out["ric"].map(lambda r: back.get(r, r))
    return out, errs


def _history_raw(ld, rics, start, end, fields, batch):
    frames, errs = [], []
    for i in range(0, len(rics), batch):
        part = rics[i:i + batch]
        df, err = attempt(ld.get_history, universe=part, fields=fields, interval="daily", start=start, end=end)
        if err:
            errs.append(err)
            # fall back to one at a time so one bad code doesn't sink the batch
            for r in part:
                d1, e1 = attempt(ld.get_history, universe=r, fields=fields, interval="daily", start=start, end=end)
                if e1 or d1 is None or len(d1) == 0:
                    continue
                d1 = d1.copy()
                d1.columns = [str(c[-1] if isinstance(c, tuple) else c) for c in d1.columns]
                d1["ric"] = r
                frames.append(d1.reset_index().rename(columns={d1.index.name or "index": "date"}))
            continue
        if df is None or len(df) == 0:
            continue
        if isinstance(df.columns, pd.MultiIndex):
            long = df.stack(level=0, future_stack=True).reset_index()
            long.columns = ["date", "ric"] + [str(c) for c in long.columns[2:]]
        else:
            long = df.reset_index()
            long.columns = ["date"] + [str(c) for c in long.columns[1:]]
            long["ric"] = part[0]
        frames.append(long)
        time.sleep(0.2)
    if not frames:
        return pd.DataFrame(), errs
    out = pd.concat(frames, ignore_index=True)
    out["date"] = pd.to_datetime(out["date"]).dt.date
    return out, errs


# ----------------------------------------------------------------------------
# probe
# ----------------------------------------------------------------------------
def probe(ld, keys, days):
    report = {"when": dt.datetime.now().isoformat(timespec="seconds"), "assets": {}}
    end = dt.date.today()
    start = end - dt.timedelta(days=int(days * 1.5))
    for k in keys:
        a = ASSETS[k]
        root = a["lseg_root"]
        r = {"lseg_root": root, "ok": False}
        print(f"\n== {k} ({a['name']}), LSEG root {root}")
        futs, how, errs = futures_list(ld, root)
        r["futures_method"], r["futures_found"], r["futures_errors"] = how, len(futs), errs[:6]
        cont, err = attempt(ld.get_data, universe=f"{root}c1", fields=["CF_LAST", "SETTLE", "OPINT_1"])
        r["continuation"] = None if err else flat(cont).to_dict("records")
        print(f"   futures: {len(futs)} via {how or 'nothing'}" + (f"   e.g. {', '.join(futs['ric'].head(4))}" if len(futs) else ""))
        if not len(futs):
            for e in errs[:3]:
                print(f"      why: {e}")
        if not len(futs):
            report["assets"][k] = r
            continue
        today = pd.Timestamp(end)
        f_use = futs[(futs["expiry"] >= today) & (futs["expiry"] <= today + pd.Timedelta(days=MAX_DTE + 40))]
        f_use = f_use.head(3)
        r["options"] = []
        sample = []
        if a.get("opt_root"):
            opts, ohow, oerrs = options_by_master(ld, a["opt_root"], today)
            n = 0 if opts is None else len(opts)
            r["options"].append({"future": f"0#{a['opt_root']}+", "method": ohow, "count": n, "errors": oerrs[:6],
                                 "sample": [] if opts is None else opts.head(6).astype(str).to_dict("records")})
            print(f"   options via {ohow or 'nothing'}: {n}" + (f"   underlying e.g. {', '.join(opts['fut'].dropna().astype(str).unique()[:3])}" if n else ""))
            for e in ([] if n else oerrs[:3]):
                print(f"      why: {e}")
            if n:
                px = futs["price"].dropna().iloc[0] if futs["price"].notna().any() else opts["strike"].median()
                sample += list(opts.iloc[(opts["strike"] - px).abs().argsort()[:8]]["ric"])
            f_use = f_use.iloc[0:0]                     # skip the per-future chains for this market
        for f in f_use.itertuples():
            opts, ohow, oerrs = list_options(ld, f.ric, root)
            n = 0 if opts is None else len(opts)
            r["options"].append({"future": f.ric, "method": ohow, "count": n, "errors": oerrs[:6],
                                 "sample": [] if opts is None else opts.head(6).astype(str).to_dict("records")})
            print(f"   options on {f.ric}: {n} via {ohow or 'nothing'}")
            if not n:
                for e in oerrs[:3]:
                    print(f"      why: {e}")
            if opts is not None and len(opts):
                px = f.price if f.price == f.price else None
                near = opts.iloc[(opts["strike"] - (px or opts["strike"].median())).abs().argsort()[:4]]
                sample += list(near["ric"])
        if sample:
            snap, err = attempt(ld.get_data, universe=sample[:8], fields=SNAP_FIELDS)
            r["snapshot_fields"] = nonnull_fields(flat(snap), SNAP_FIELDS) if not err else {"error": err}
            print(f"   snapshot fields with values: {r['snapshot_fields']}")
            hist, herrs = history(ld, sample[:8], start.isoformat(), end.isoformat())
            if len(hist):
                fields = {f: int(pd.to_numeric(hist[f], errors="coerce").notna().sum()) for f in HIST_FIELDS if f in hist}
                days_seen = sorted(hist["date"].unique())
                bdays = pd.bdate_range(days_seen[0], days_seen[-1]).date
                missing = [d.isoformat() for d in bdays if d not in set(days_seen)]
                oi_col = "OPINT_1" if "OPINT_1" in hist else None
                oi_gaps = 0
                if oi_col:
                    for _, s in hist.groupby("ric"):
                        v = pd.to_numeric(s.sort_values("date")[oi_col], errors="coerce")
                        oi_gaps += int(v.isna().sum())
                r["history"] = {"rics": int(hist["ric"].nunique()), "rows": len(hist), "first": str(days_seen[0]), "last": str(days_seen[-1]),
                                "fields_with_values": fields, "weekdays_missing": missing[:20], "oi_blank_values": oi_gaps}
                r["ok"] = bool(fields.get("OPINT_1"))
                print(f"   history: {len(hist)} rows {days_seen[0]}..{days_seen[-1]}, fields {fields}, "
                      f"{len(missing)} weekdays missing (holidays?), blank OI {oi_gaps}")
            else:
                r["history"] = {"error": herrs[:4]}
                print(f"   history: nothing came back {herrs[:1]}")
        report["assets"][k] = r
    os.makedirs(DATA, exist_ok=True)
    path = os.path.join(DATA, "probe_report.json")
    with open(path, "w") as fh:
        json.dump(report, fh, indent=1, default=str)
    print("\nSummary")
    for k, r in report["assets"].items():
        oc = sum(o["count"] for o in r.get("options", []))
        print(f"  {k:4s} {'OK ' if r['ok'] else '-- '} futures {r.get('futures_found', 0):3d}  options {oc:5d}  "
              f"open-interest history: {'yes' if r['ok'] else 'NO'}")
    print(f"\nWrote {path}. Send me that file (or paste this summary) and I'll lock in the codes that worked.")


# ----------------------------------------------------------------------------
# pull
# ----------------------------------------------------------------------------
def und_lookup(und):
    """Underlying price for (future, day). If LSEG has no price that day, carry the last one forward and
    mark the row estimated (est=1) instead of dropping every option row for that day."""
    srt = {f: sorted((d, v) for d, v in m.items() if v == v) for f, m in und.items()}

    def get(fut, d):
        m = und.get(fut, {})
        v = m.get(d)
        if v is not None and v == v:
            return v, 0
        prev = [x for x in srt.get(fut, []) if x[0] < d]
        return (prev[-1][1], 1) if prev else (np.nan, 0)
    return get


def pull(ld, keys, days, start=None, end=None, out_name=None):
    end = dt.date.fromisoformat(end) if end else dt.date.today()
    start = dt.date.fromisoformat(start) if start else end - dt.timedelta(days=int(days * 1.5))
    raw_dir = os.path.join(DATA, "raw" if not out_name else f"raw_{out_name}")
    os.makedirs(raw_dir, exist_ok=True)
    for k in keys:
        a = ASSETS[k]
        root = a["lseg_root"]
        t0 = time.time()
        if a.get("kind") == "equity":
            import fetch_extra
            fetch_extra.pull_equity(ld, k, start, end, raw_dir)
            continue
        futs, how, ferrs = futures_list(ld, root)
        n_all = len(futs)
        today = pd.Timestamp(end)
        futs = futs[(futs["expiry"] >= today) & (futs["expiry"] <= today + pd.Timedelta(days=MAX_DTE + 60))]
        if not len(futs):
            print(f"{k}: no futures found, skipped (LSEG listed {n_all}, none expiring in range)")
            for e in ferrs[:3]:
                print(f"      why: {e}")
            continue
        fh, _ = history(ld, list(futs["ric"]), start.isoformat(), end.isoformat(), fields=["SETTLE", "TRDPRC_1"])
        und = {}
        if len(fh):
            pcol = "SETTLE" if "SETTLE" in fh and pd.to_numeric(fh["SETTLE"], errors="coerce").notna().any() else "TRDPRC_1"
            for r_, s in fh.groupby("ric"):
                und[r_] = dict(zip(s["date"], pd.to_numeric(s[pcol], errors="coerce")))
        n_futs = len(futs)
        opt_frames = []
        if a.get("opt_root"):
            mo, _, _ = options_by_master(ld, a["opt_root"], today)
            if mo is not None and len(mo):
                mo = attach_future(mo, futs)
                mo = mo[(mo["expiry"] - today).dt.days.between(0, MAX_DTE)]
                need = [f for f in mo["fut"].dropna().astype(str).unique() if f not in und]
                if need:
                    fh2, _ = history(ld, need, start.isoformat(), end.isoformat(), fields=["SETTLE", "TRDPRC_1"])
                    for r_, s in (fh2.groupby("ric") if len(fh2) else []):
                        pc = "SETTLE" if pd.to_numeric(s["SETTLE"], errors="coerce").notna().any() else "TRDPRC_1"
                        und[r_] = dict(zip(s["date"], pd.to_numeric(s[pc], errors="coerce")))
                keep = []
                for fr, g in mo.groupby("fut"):
                    px = next((v for d, v in sorted(und.get(fr, {}).items(), reverse=True) if v == v), None)
                    if px:
                        g = g[(g["strike"] - px).abs() <= px * a["bin_pct"] / 100 * 14]
                    keep.append(g)
                if keep:
                    opt_frames.append(pd.concat(keep, ignore_index=True))
            futs = futs.iloc[0:0]                       # options already listed from the master chain
        for f in futs.itertuples():
            opts, ohow, _ = list_options(ld, f.ric, root)
            if opts is None:
                continue
            opts["expiry"] = opts["expiry"].fillna(f.expiry)
            opts = opts[(opts["expiry"] - today).dt.days.between(0, MAX_DTE)]
            last_px = next((v for d, v in sorted(und.get(f.ric, {}).items(), reverse=True) if v == v), f.price)
            if last_px and last_px == last_px:
                span = last_px * a["bin_pct"] / 100 * 14
                opts = opts[(opts["strike"] - last_px).abs() <= span]
            opts = opts.assign(fut=f.ric)
            opt_frames.append(opts)
        if a.get("series") == "monthly" and len(futs):
            # the futures' own chains only list quarterlies for ES/NQ; search lists every series on each future
            n_before = sum(len(x) for x in opt_frames)
            n_search = 0
            for f in futs.itertuples():
                so, _, _ = options_by_search(ld, f.ric)
                if so is None or not len(so):
                    continue
                so = so[(so["expiry"] - today).dt.days.between(0, MAX_DTE)]
                last_px = next((v for d, v in sorted(und.get(f.ric, {}).items(), reverse=True) if v == v), f.price)
                if last_px and last_px == last_px:
                    so = so[(so["strike"] - last_px).abs() <= last_px * a["bin_pct"] / 100 * 14]
                n_search += len(so)
                opt_frames.append(so.assign(fut=f.ric))
            print(f"{k}: + {n_search} contracts from LSEG search (every series on these futures; weeklies get dropped next)")
        if not opt_frames:
            print(f"{k}: no options found, skipped (run --probe)")
            continue
        opts = pd.concat(opt_frames, ignore_index=True)
        opts["bare"] = opts["ric"].astype(str).str.lstrip("/")
        opts = opts.drop_duplicates("bare").drop(columns="bare")
        if a.get("expiry_rule"):
            keep = pd.Series([bool(pd.notna(e) and expiry_ok(k, pd.Timestamp(e).date())) for e in opts["expiry"]], index=opts.index)
            dropped = int((~keep).sum())
            opts = opts[keep]
            if dropped:
                print(f"{k}: left out {dropped} weekly-expiry contracts")
        if not len(opts):
            print(f"{k}: no options left after the filters, skipped")
            continue
        print(f"{k}: {n_futs} futures, {len(opts)} option contracts in range; pulling history ...")
        hist, herrs = history(ld, list(opts["ric"]), start.isoformat(), end.isoformat())
        if not len(hist):
            print(f"{k}: history came back empty {herrs[:1]}")
            continue
        m = hist.merge(opts, on="ric", how="left")
        get_und = und_lookup(und)
        ue = [get_und(fr, d) for fr, d in zip(m["fut"], m["date"])]
        rows = pd.DataFrame({
            "date": m["date"].astype(str), "asset": k, "ric": m["ric"], "expiry": pd.to_datetime(m["expiry"]).dt.date.astype(str),
            "strike": m["strike"], "cp": m["cp"],
            "oi": pd.to_numeric(m.get("OPINT_1"), errors="coerce"),
            "settle": pd.to_numeric(m.get("SETTLE"), errors="coerce").fillna(pd.to_numeric(m.get("TRDPRC_1"), errors="coerce")),
            "iv": pd.to_numeric(m.get("IMP_VOLT"), errors="coerce") / 100 if "IMP_VOLT" in m else np.nan,
            "volume": pd.to_numeric(m.get("ACVOL_UNS"), errors="coerce") if "ACVOL_UNS" in m else np.nan,
            "und": [u for u, _ in ue],
            "est": [e for _, e in ue],
        })[ROW_COLUMNS]
        rows = rows.dropna(subset=["oi", "und"])
        rows.to_csv(os.path.join(raw_dir, f"{k}.csv.gz"), index=False)
        n_est = int(rows["est"].sum())
        print(f"{k}: {len(rows):,} rows, {rows['date'].nunique()} days"
              + (f", {n_est:,} rows with an estimated futures price (marked, not used)" if n_est else "")
              + f"  [{time.time() - t0:.0f}s]")
    target = "rows.csv.gz" if not out_name else f"rows_{out_name}.csv.gz"
    parts = [pd.read_csv(os.path.join(raw_dir, f)) for f in sorted(os.listdir(raw_dir)) if f.endswith(".csv.gz")]
    if parts:
        allrows = pd.concat(parts, ignore_index=True)
        if "est" not in allrows:
            allrows["est"] = 0
        allrows["est"] = allrows["est"].fillna(0).astype(int)
        allrows.to_csv(os.path.join(DATA, target), index=False)
        nxt = "python3 build.py" if not out_name else f"python3 build.py --rows data/{target} --out {out_name}"
        print(f"\nWrote data/{target}: {len(allrows):,} rows, {allrows['asset'].nunique()} markets. Next: {nxt}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--pull", action="store_true")
    ap.add_argument("--discover", action="store_true", help="list every option series LSEG has on a market's futures")
    ap.add_argument("--probe-expired", action="store_true", help="find LSEG's codes for options that have already expired")
    ap.add_argument("--pull-expired", action="store_true", help="history for expired options in --start..--end")
    ap.add_argument("--assets", default=",".join(MAIN_ASSETS))
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--start", help="YYYY-MM-DD (history window start)")
    ap.add_argument("--end", help="YYYY-MM-DD (history window end)")
    ap.add_argument("--out", help="name for a separate data set, e.g. event_mar (keeps the main rows untouched)")
    a = ap.parse_args()
    keys = [k.strip() for k in a.assets.split(",") if k.strip() in ASSETS]
    if not (a.probe or a.pull or a.discover or a.probe_expired or a.pull_expired):
        ap.print_help()
        return
    import lseg.data as ld
    ld.open_session()
    try:
        if a.probe:
            probe(ld, keys, a.days)
        if a.discover:
            import fetch_extra
            fetch_extra.discover(ld, keys)
        if a.probe_expired:
            import fetch_extra
            fetch_extra.probe_expired(ld, keys, a.start or "2026-03-23")
        if a.pull_expired:
            import fetch_extra
            fetch_extra.pull_expired(ld, keys, a.start, a.end, a.out or "expired")
        if a.pull:
            pull(ld, keys, a.days, a.start, a.end, a.out)
    except Exception:                                                # noqa: BLE001
        traceback.print_exc()
    finally:
        ld.close_session()


if __name__ == "__main__":
    main()

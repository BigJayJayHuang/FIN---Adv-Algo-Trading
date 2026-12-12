#!/usr/bin/env python3
"""
Kalshi exploration (not part of the engine yet), v2: curated outcome markets only. Run on the Mac:

    ../../venv/bin/python kalshi_probe.py

Kalshi's public API needs no login. This:
  1. lists every series in the categories that can move our futures (economics, financials, companies, politics, world)
  2. keeps the ones whose title matches a topic we can map to a market (Fed / rates, inflation, oil / Iran,
     Nvidia / Jensen Huang, gold, stocks, Treasuries, yen, recession ...)
  3. pulls every market in those series that was open between --start and --end, plus its daily price history
     (yes price, volume, open interest)
and writes data/kalshi/markets.csv (one row per market), data/kalshi/daily.csv (one row per market per day),
and data/kalshi/series.json. Nothing here trades or needs an account.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import re
import sys
import time

import requests

BASE = "https://api.elections.kalshi.com/trade-api/v2"
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "data", "kalshi")
# v2: the outcome markets that carry information of their own (price-range markets on S&P, Nasdaq, 10Y, USD/JPY
# just mirror the futures we already have, so they're left out)
SERIES = {
    "KXFED": "fed", "KXFEDFUNDSYEAR": "fed", "KXRATECUTCOUNT": "fed", "KXFEDCUT": "fed", "KXFEDHIKE": "fed", "KXEFFR": "fed",
    "KXEMERCUTS": "fed", "KXCPI": "inflation", "KXCPICORE": "inflation", "KXCPINDEX": "inflation",
    "KXCEONVDA": "nvidia", "KXNVDACEO": "nvidia", "KXNVDACEOINT": "nvidia", "KXNVDACEODATE": "nvidia", "KXBOARDJHUA": "nvidia",
    "KXJOINJENSENHUANG": "nvidia",
    "KXUSAIRANAGREEMENT": "iran", "KXUSIRANMEETING": "iran", "KXHORMUZNORM": "iran", "KXIRANWTICOMBO": "iran",
    "KXHORMUZWEEKLY": "iran", "KXNBERRECESSQ": "recession", "KXRECSSNBER": "recession", "KXTECHRECESS": "recession",
    "KXPAYROLLS": "jobs", "KXU3": "jobs", "KXNGASMAX": "natgas", "KXNGASMIN": "natgas",
}
CATEGORIES = ["Economics", "Financials", "Companies", "Politics", "World", "Climate and Weather", "Science and Technology"]
TOPICS = {
    "fed":       r"\bfed\b|fomc|federal reserve|fed funds|rate (cut|hike)|interest rate|powell|warsh|hassett",
    "inflation": r"\bcpi\b|inflation|\bpce\b",
    "jobs":      r"payroll|unemployment|jobs report|\bnfp\b",
    "gdp":       r"\bgdp\b|recession",
    "oil":       r"\boil\b|crude|\bwti\b|brent|opec|gas price|gasoline",
    "iran":      r"iran|hormuz|ceasefire|israel",
    "nvidia":    r"nvidia|nvda|jensen|huang",
    "stocks":    r"s&p|\bspx\b|nasdaq|dow jones|stock market|\bspy\b|\bqqq\b",
    "treasury":  r"treasury|10-year|10 year|yield",
    "gold":      r"\bgold\b|silver",
    "yen":       r"\byen\b|\bjpy\b|japan|boj|bank of japan",
    "natgas":    r"natural gas|henry hub",
    "tariff":    r"tariff|trade war|china trade",
}
S = requests.Session()
S.headers["Accept"] = "application/json"


def num(d, key):
    """Kalshi renamed fields (e.g. close -> close_dollars, volume -> volume_fp). Take whichever exists, as a
    number; prices come back in cents (0-100)."""
    if not isinstance(d, dict):
        return None
    for k, scale in ((key, 1), (key + "_dollars", 100), (key + "_fp", 1), (key + "_cents", 1)):
        v = d.get(k)
        if v is None or v == "":
            continue
        try:
            return float(v) * scale
        except (TypeError, ValueError):
            continue
    return None


def get(path, **params):
    time.sleep(0.12)                      # stay under the per-second limit
    for wait in (1, 3, 10, 30):
        try:
            r = S.get(BASE + path, params={k: v for k, v in params.items() if v is not None}, timeout=30)
            if r.status_code == 429:
                print(f"   rate limited, waiting {wait}s", flush=True)
                time.sleep(wait)
                continue
            r.raise_for_status()
            return r.json()
        except requests.RequestException as e:
            print(f"   {path}: {e}", flush=True)
            time.sleep(wait)
    return {}


def topic_of(text):
    t = text.lower()
    return [k for k, rx in TOPICS.items() if re.search(rx, t)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2026-09-01")
    ap.add_argument("--end", default=dt.date.today().isoformat())
    ap.add_argument("--max-markets", type=int, default=1500, help="cap on markets pulled (history calls)")
    a = ap.parse_args()
    t0 = int(dt.datetime.fromisoformat(a.start).replace(tzinfo=dt.timezone.utc).timestamp())
    t1 = int((dt.datetime.fromisoformat(a.end) + dt.timedelta(days=1)).replace(tzinfo=dt.timezone.utc).timestamp())
    os.makedirs(OUT, exist_ok=True)

    # 1-2. the curated series
    series = {}
    for st, topic in SERIES.items():
        d = get(f"/series/{st}")
        info = d.get("series") or {}
        series[st] = {"ticker": st, "title": info.get("title"), "category": info.get("category"), "topics": [topic],
                      "frequency": info.get("frequency")}
    print(f"{len(series)} series", flush=True)
    with open(os.path.join(OUT, "series.json"), "w") as fh:
        json.dump(series, fh, indent=1)
    raw = {}

    # 3. markets open during the window, per series
    markets = []
    for i, (st, s) in enumerate(sorted(series.items())):
        cursor = None
        n = 0
        while True:
            d = get("/markets", series_ticker=st, min_close_ts=t0, limit=1000, cursor=cursor)
            if d.get("markets") and "market" not in raw:
                raw["market"] = d["markets"][0]
            for m in d.get("markets", []) or []:
                open_ts = m.get("open_time")
                try:
                    o = int(dt.datetime.fromisoformat(open_ts.replace("Z", "+00:00")).timestamp()) if open_ts else 0
                except ValueError:
                    o = 0
                if o and o > t1:
                    continue
                markets.append({"series": st, "ticker": m.get("ticker"), "event": m.get("event_ticker"),
                                "title": m.get("title"), "subtitle": m.get("yes_sub_title") or m.get("subtitle"),
                                "topics": ",".join(s["topics"]), "open_time": m.get("open_time"), "close_time": m.get("close_time"),
                                "status": m.get("status"), "result": m.get("result"), "volume": num(m, "volume"),
                                "open_interest": num(m, "open_interest"), "last_price": num(m, "last_price"),
                                "strike_type": m.get("strike_type"), "floor_strike": m.get("floor_strike"),
                                "cap_strike": m.get("cap_strike")})
                n += 1
            cursor = d.get("cursor")
            if not cursor:
                break
        if n:
            print(f"  {st:24s} {n:4d} markets  {s['title'][:70]}", flush=True)
    print(f"\n{len(markets)} markets across {len(series)} series", flush=True)
    keys = list(markets[0].keys()) if markets else []
    with open(os.path.join(OUT, "markets.csv"), "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=keys)
        w.writeheader()
        w.writerows(markets)

    # daily history for the busiest markets first (volume), capped
    markets.sort(key=lambda m: -(m.get("volume") or 0))
    rows = []
    for j, m in enumerate(markets[: a.max_markets]):
        d = get(f"/series/{m['series']}/markets/{m['ticker']}/candlesticks", start_ts=t0, end_ts=t1, period_interval=1440)
        if d.get("candlesticks") and "candle" not in raw:
            raw["candle"] = d["candlesticks"][0]
            with open(os.path.join(OUT, "raw_sample.json"), "w") as fh:
                json.dump(raw, fh, indent=1)
        for c in d.get("candlesticks", []) or []:
            price = c.get("price") or {}
            yb, ya = c.get("yes_bid") or {}, c.get("yes_ask") or {}
            rows.append({"ticker": m["ticker"], "series": m["series"],
                         "date": dt.datetime.fromtimestamp(c.get("end_period_ts", 0), dt.timezone.utc).date().isoformat(),
                         "close": num(price, "close"), "mean": num(price, "mean"), "bid": num(yb, "close"), "ask": num(ya, "close"),
                         "volume": num(c, "volume"), "open_interest": num(c, "open_interest")})
        if (j + 1) % 50 == 0:
            print(f"  history: {j + 1}/{min(len(markets), a.max_markets)} markets, {len(rows):,} rows", flush=True)
        time.sleep(0.06)
    with open(os.path.join(OUT, "daily.csv"), "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["ticker", "series", "date", "close", "mean", "bid", "ask", "volume", "open_interest"])
        w.writeheader()
        w.writerows(rows)
    with open(os.path.join(OUT, "raw_sample.json"), "w") as fh:
        json.dump(raw, fh, indent=1)
    filled = sum(1 for r in rows if r["close"] is not None or r["bid"] is not None)
    print(f"rows with a price: {filled:,} of {len(rows):,}")
    print(f"\nWrote data/kalshi/: series.json, markets.csv ({len(markets)}), daily.csv ({len(rows):,} rows). Tell Claude it's done.")


if __name__ == "__main__":
    main()

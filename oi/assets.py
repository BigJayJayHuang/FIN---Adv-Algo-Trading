"""
The 10 markets we watch for open-interest chunks, and the one data format everything uses.

Standard row format (one row per option contract per day) - fetch_oi.py writes it, Sanji
can hand us the same thing, and everything downstream reads ONLY this:

    date        YYYY-MM-DD   the trading day the open interest belongs to
    asset       key below    e.g. "NQ"
    ric         str          the option's LSEG code (or any unique contract id)
    expiry      YYYY-MM-DD
    strike      float        in the futures' own price units
    cp          "C" / "P"
    oi          float        open interest, contracts (NaN = not reported that day)
    settle      float        option settlement / last price (optional)
    iv          float        implied vol, decimal (optional)
    volume      float        contracts traded that day (optional)
    und         float        price of the underlying future for that expiry
    est         0 / 1        1 = estimated (LSEG had a hole; filled from the days around it). Estimated
                             values are shown but never used to flag, grow, shrink or score a chunk.
"""
import datetime as _dt

ROW_COLUMNS = ["date", "asset", "ric", "expiry", "strike", "cp", "oi", "settle", "iv", "volume", "und", "est"]

# notional per contract = mult * underlying price (in USD), except where notional_fixed is set.
# lseg_root: LSEG's code for the futures (continuation = root + "c1"); several differ from CME's.
# opt_root:  set when the options are listed under their own master chain (0#SRA+, 0#JPU+) with one
#            chain per option expiry month, instead of one chain per futures contract (0#/CLF27+).
#            SOFR (monthly options on quarterly futures) and yen (options code JPU) work this way.
# series:    "monthly" = besides the options on each futures contract's own chain (quarterlies for ES/NQ),
#            also list every option series on that future through LSEG search and keep the standard
#            monthly expiries (see expiry_ok below). Weeklies are left out on purpose.
# test_only: case-study markets (pulled for a test, kept off the main dashboard).
# bin_pct: width of one moneyness bucket in % of the price (rates move far less than oil, so each
#          market gets its own); the grid runs 12 buckets each side of the money.
# risk_on: +1 if calls on it are the "risk-on" side (stocks, oil, copper); -1 if calls are the
#          "risk-off" side (Treasuries, gold, yen). Used to check whether chunks in different
#          markets are telling the same story.
ASSETS = {
    "ES":  {"name": "S&P 500 E-mini",   "area": "Stocks",   "cme": "ES",  "lseg_root": "ES",  "mult": 50,        "risk_on": 1,  "proxy": "SPY", "strike_step": 25, "bin_pct": 2, "series": "monthly", "expiry_rule": "third_friday_or_eom"},
    "NQ":  {"name": "Nasdaq-100 E-mini", "area": "Stocks",  "cme": "NQ",  "lseg_root": "NQ",  "mult": 20,        "risk_on": 1,  "proxy": "QQQ", "strike_step": 100, "bin_pct": 2.5, "series": "monthly", "expiry_rule": "third_friday_or_eom"},
    "ZN":  {"name": "10-Year T-Note",    "area": "Rates",   "cme": "ZN",  "lseg_root": "TY",  "mult": 1000,      "risk_on": -1, "proxy": "IEF", "strike_step": 0.5, "bin_pct": 0.5, "series": "monthly", "expiry_rule": "treasury_monthly"},
    "SR3": {"name": "3-Month SOFR",      "area": "Rates",   "cme": "SR3", "lseg_root": "SRA", "opt_root": "SRA", "mult": 2500,      "risk_on": -1, "proxy": "SHY", "strike_step": 0.125, "notional_fixed": 1_000_000, "bin_pct": 0.1},
    "CL":  {"name": "WTI Crude Oil",     "area": "Energy",  "cme": "CL",  "lseg_root": "CL",  "mult": 1000,      "risk_on": 1,  "proxy": "USO", "strike_step": 1, "bin_pct": 4},
    "NG":  {"name": "Natural Gas",       "area": "Energy",  "cme": "NG",  "lseg_root": "NG",  "mult": 10000,     "risk_on": 1,  "proxy": "UNG", "strike_step": 0.1, "bin_pct": 6},
    "GC":  {"name": "Gold",              "area": "Metals",  "cme": "GC",  "lseg_root": "GC",  "mult": 100,       "risk_on": -1, "proxy": "GLD", "strike_step": 25, "bin_pct": 2.5},
    "SI":  {"name": "Silver",            "area": "Metals",  "cme": "SI",  "lseg_root": "SI",  "mult": 5000,      "risk_on": -1, "proxy": "SLV", "strike_step": 0.5, "bin_pct": 4},
    "HG":  {"name": "Copper",            "area": "Metals",  "cme": "HG",  "lseg_root": "HG",  "mult": 25000,     "risk_on": 1,  "proxy": "CPER", "strike_step": 0.05, "bin_pct": 3},
    "6J":  {"name": "Japanese Yen",      "area": "Currency", "cme": "6J", "lseg_root": "JY",  "opt_root": "JPU", "mult": 12_500_000, "risk_on": -1, "proxy": "FXY", "strike_step": 0.00005, "bin_pct": 1.5},
    # case study only: Nvidia's own options (stock options, 100 shares each), for the Jensen Huang test
    "NVDA": {"name": "Nvidia (case study)", "area": "Case study", "cme": "-", "lseg_root": "NVDA.O", "kind": "equity",
             "opt_chain": "0#NVDA*.U", "mult": 100, "risk_on": 1, "proxy": "NVDA", "strike_step": 2.5, "bin_pct": 2.5,
             "expiry_rule": "third_friday", "test_only": True},
}
MAIN_ASSETS = [k for k, v in ASSETS.items() if not v.get("test_only")]

# Scheduled, public events. A chunk whose options expire just after one of these is probably
# someone hedging a known date, not someone who knows something. Extend as needed.
SCHEDULED_EVENTS = {
    "FOMC": ["2026-12-09", "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09"],
    "CPI":  ["2026-12-10", "2027-01-13", "2027-02-10", "2027-03-10", "2027-04-13", "2027-05-12"],
    "OPEC": ["2026-12-06", "2027-06-01"],
}
EVENT_ASSETS = {"FOMC": None, "CPI": None, "OPEC": ["CL", "NG"]}   # None = affects every market


def _third_friday(y, m):
    d = _dt.date(y, m, 15)
    return d + _dt.timedelta(days=(4 - d.weekday()) % 7)


def _last_bday(y, m):
    d = (_dt.date(y + (m == 12), m % 12 + 1, 1)) - _dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= _dt.timedelta(days=1)
    return d


def expiry_ok(asset: str, e: _dt.date) -> bool:
    """Keep the standard monthly/quarterly expiries, drop weeklies. Holidays can move an expiry a day early,
    so each rule allows the business day before."""
    rule = ASSETS[asset].get("expiry_rule")
    if not rule:
        return True
    cands = []
    if rule in ("third_friday", "third_friday_or_eom"):
        cands.append(_third_friday(e.year, e.month))
    if rule == "third_friday_or_eom":
        cands.append(_last_bday(e.year, e.month))
    if rule == "treasury_monthly":
        # the last Friday at least 2 business days before the month's last business day
        lb = _last_bday(e.year, e.month)
        d, n = lb, 0
        while n < 2:
            d -= _dt.timedelta(days=1)
            if d.weekday() < 5:
                n += 1
        while d.weekday() != 4:
            d -= _dt.timedelta(days=1)
        cands.append(d)
    for c in cands:
        b = c - _dt.timedelta(days=1 if c.weekday() else 3)
        if e in (c, b):
            return True
    return False


def notional(asset: str, und: float) -> float:
    a = ASSETS[asset]
    return float(a.get("notional_fixed") or a["mult"] * und)

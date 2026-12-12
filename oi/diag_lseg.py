"""
Quick LSEG check: prints exactly what LSEG returns for a few codes, errors included.
Run with LSEG Workspace open:   ../../venv/bin/python diag_lseg.py
"""
import datetime as dt
import warnings

import pandas as pd

warnings.filterwarnings("ignore")
pd.set_option("display.width", 200, "display.max_columns", 20, "display.max_rows", 30)
import lseg.data as ld


def show(title, fn):
    print(f"\n--- {title}")
    try:
        out = fn()
        if out is None or len(out) == 0:
            print("    (empty)")
        else:
            print(out.head(12).to_string())
    except Exception as e:
        print(f"    ERROR {type(e).__name__}: {str(e)[:300]}")


ld.open_session()
today = dt.date.today()
start = (today - dt.timedelta(days=10)).isoformat()

# 1. is the session working at all? (a stock that worked in the homework)
show("stock sanity check: AAPL.O", lambda: ld.get_data(universe="AAPL.O", fields=["CF_LAST", "TRDPRC_1"]))

# 2. continuation futures (front month) - which root codes exist?
for r in ["ESc1", "NQc1", "TYc1", "SRAc1", "CLc1", "NGc1", "GCc1", "SIc1", "HGc1", "JYc1", "1YMc1", "CLc2"]:
    show(f"continuation {r}", lambda r=r: ld.get_data(universe=r, fields=["CF_LAST", "SETTLE", "OPINT_1", "EXPIR_DATE", "DSPLY_NAME"]))

# 3. futures chains - what do they return, and with which column names?
for c in ["0#ES:", "0#ES+", "0#CL:", "0#CL+", "0#GC:"]:
    show(f"chain {c}", lambda c=c: ld.get_data(universe=c, fields=["CF_LAST", "EXPIR_DATE", "OPINT_1", "DSPLY_NAME"]))

# 4. chain constituents another way
try:
    from lseg.data.discovery import Chain
    for c in ["0#ES:", "0#CL:"]:
        try:
            print(f"\n--- Chain('{c}').constituents ->", Chain(c).constituents[:15])
        except Exception as e:
            print(f"\n--- Chain('{c}') ERROR {type(e).__name__}: {str(e)[:300]}")
except Exception as e:
    print("\n--- no lseg.data.discovery.Chain:", e)

# 5. search for futures options (does search work, and what fields come back?)
try:
    from lseg.data import discovery
    print("\n--- search views available:", [v for v in dir(discovery.Views) if v.isupper()][:30])
    for q in ["CL crude oil futures option", "E-mini S&P 500 option"]:
        show(f"search '{q}'", lambda q=q: discovery.search(query=q, top=10,
             select="RIC,DocumentTitle,StrikePrice,ExpiryDate,CallPutOption,UnderlyingQuoteRIC,RCSAssetCategoryLeaf"))
except Exception as e:
    print("\n--- search ERROR", type(e).__name__, str(e)[:300])

# 6. daily history on a continuation future (does OPINT_1 history work?)
show("history CLc1 OPINT_1/SETTLE", lambda: ld.get_history(universe="CLc1", fields=["OPINT_1", "SETTLE", "TRDPRC_1"], interval="daily", start=start))

ld.close_session()
print("\nDone. Paste everything above back to Claude.")

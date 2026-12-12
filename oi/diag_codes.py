"""
Find LSEG's option codes for SOFR and yen futures options (their option codes differ from the
futures codes). Run with LSEG Workspace open:   ../../venv/bin/python diag_codes.py
"""
import warnings

import pandas as pd

warnings.filterwarnings("ignore")
pd.set_option("display.width", 250, "display.max_columns", 10, "display.max_colwidth", 120, "display.max_rows", 40)
import lseg.data as ld
from lseg.data import discovery

ld.open_session()
SEL = "RIC,DocumentTitle,UnderlyingQuoteRIC,ExpiryDate,StrikePrice,RCSAssetCategoryLeaf"
for q in ["Three Month SOFR Future Option", "SOFR options chain CME", "Japanese Yen Future Option",
          "JPY USD currency future option CME chain"]:
    print(f"\n=== search: {q}")
    try:
        df = discovery.search(query=q, top=15, select=SEL)
        print(df.to_string() if len(df) else "  (nothing)")
    except Exception as e:
        print("  ERROR", type(e).__name__, str(e)[:300])

for chain in ["0#SR3+", "0#/SR3H27+", "0#SR3H27+", "0#SRA+", "0#JY+", "0#/JYH27+", "0#JPU+", "0#6J+"]:
    print(f"\n=== chain {chain}")
    try:
        df = ld.get_data(universe=chain, fields=["DSPLY_NAME", "STRIKE_PRC", "EXPIR_DATE", "PUTCALLIND", "OPINT_1"])
        print(df.head(10).to_string() if len(df) else "  (empty)")
    except Exception as e:
        print("  ERROR", type(e).__name__, str(e)[:200])

ld.close_session()
print("\nDone. Paste everything above back to Claude.")

"""
Data coverage check: the professor's "make sure there are no gaps" step.

For every market: which trading days are missing entirely, how many contract-days are missing
inside each contract's own life (between its first and last appearance, before expiry), and
how many open-interest values are blank or suspicious (drops to zero then comes back).
"""
from __future__ import annotations

import pandas as pd


def report(rows: pd.DataFrame) -> dict:
    df = rows.copy()
    df["date"] = pd.to_datetime(df["date"]).dt.date
    all_days = sorted(df["date"].unique())
    out = {"days": len(all_days), "first": all_days[0].isoformat(), "last": all_days[-1].isoformat(), "assets": {}}
    for a, g in df.groupby("asset"):
        have = set(g["date"])
        missing_days = [d.isoformat() for d in all_days if d not in have]
        expected = present = 0
        partial = {}
        blank = int(g["oi"].isna().sum())
        zero_flip = 0
        for ric, s in g.groupby("ric"):
            ds = sorted(s["date"])
            life = [d for d in all_days if ds[0] <= d <= ds[-1]]
            expected += len(life)
            present += len(ds)
            for d in set(life) - set(ds):
                if d in have:
                    partial[d] = partial.get(d, 0) + 1
            o = s.sort_values("date")["oi"].tolist()
            zero_flip += sum(1 for i in range(1, len(o) - 1) if o[i] == 0 and (o[i - 1] or 0) > 0 and (o[i + 1] or 0) > 0)
        out["assets"][a] = {
            "contracts": int(g["ric"].nunique()),
            "missing_days": missing_days,
            "partial_days": [{"date": d.isoformat(), "contracts_missing": n} for d, n in sorted(partial.items())],
            "coverage": round(present / expected, 4) if expected else None,
            "blank_oi": blank, "zero_flips": zero_flip,
            "ok": not missing_days and not partial and blank == 0 and zero_flip == 0,
        }
    return out

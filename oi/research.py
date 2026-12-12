"""
Does any of this mean anything? Preliminary tests on whatever history we have.

Everything here is labeled "preliminary": with ~60 trading days we can check the engine behaves sensibly,
not prove the thesis. Each test compares chunks with the same thing done on ordinary days.

  outcomes      one row per chunk: what the futures did 5/10/20 trading days after we could have known
                (OI for day d is published the next morning, so every test enters on the NEXT trading day)
  direction     did the price move the way the chunk points (calls up, puts down)? vs random days,
                permutation p-value, and a Hoeffding go/no-go on the hit rate
  spread        Jake's idea: a credit spread on the side the chunk agrees with, priced with real option
                settles, vs the same spread opened on every other day
  magnet        for chunks that expired inside the data: did the price end closer to the chunk's strikes
                than comparable strikes did?
  events        scorecard for each event in events_lib.py
"""
from __future__ import annotations

import math
from collections import defaultdict

import numpy as np
import pandas as pd

from assets import ASSETS
from events_lib import EVENTS, LOOKBACK

HORIZONS = (5, 10, 20)
RNG = np.random.default_rng(535)


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------
def und_table(df: pd.DataFrame):
    """Futures price per (asset, expiry) per real day, plus each market's trading days."""
    real = df[df["est"] == 0]
    px = real.groupby(["asset", "expiry", "date"])["und"].median()
    days = {a: sorted(g["date"].unique()) for a, g in real.groupby("asset")}
    front = {}
    for a, g in real.groupby("asset"):
        # the "market" price: nearest expiry with at least 15 days left, day by day
        g2 = g[g["dte"] >= 15].sort_values("dte").groupby("date").first()["und"]
        front[a] = g2.to_dict()
    return px.to_dict(), days, front


def fwd(px, days, asset, expiry, d, h):
    """Return from the next trading day after d (when the OI became known) to h trading days after that."""
    ds = days.get(asset, [])
    if d not in ds:
        return None
    i = ds.index(d) + 1
    if i + h >= len(ds):
        return None
    p0 = px.get((asset, expiry, ds[i]))
    p1 = px.get((asset, expiry, ds[i + h]))
    if not p0 or not p1 or p0 != p0 or p1 != p1:
        return None
    return p1 / p0 - 1


def chunk_dir(c):
    return 1 if c["cp"] == "C" else -1


# ----------------------------------------------------------------------------
# outcomes + direction test
# ----------------------------------------------------------------------------
def outcomes(chunks: dict, df: pd.DataFrame, cut):
    px, days, _ = und_table(df)
    rows = []
    for c in chunks.values():
        if c.get("preexisting"):
            continue                    # built before our data started: timing unknown
        first_notable = c.get("notable_days", [None])[0] if c.get("notable_days") else None
        r = {"id": c["id"], "asset": c["asset"], "cp": c["cp"], "expiry": c["expiry"], "dir": chunk_dir(c),
             "created": c["created"], "first_notable": first_notable, "strength": round(max([x[3] for x in c["series"] if x[3] is not None] or [0]), 3),
             "noise_share": c.get("noise_share"), "tags": ",".join(t[0] for t in c["tags"]),
             "storm": any(t[0] in ("standout", "stormnoise") for t in c["tags"]),
             "against": any(t[0] == "against" for t in c["tags"])}
        for h in HORIZONS:
            x = fwd(px, days, c["asset"], c["expiry"], c["created"], h)
            r[f"ret{h}"] = x
            r[f"sret{h}"] = None if x is None else x * r["dir"]
            if first_notable is not None:
                y = fwd(px, days, c["asset"], c["expiry"], first_notable, h)
                r[f"nsret{h}"] = None if y is None else y * r["dir"]
        rows.append(r)
    return pd.DataFrame(rows)


def hoeffding(hits: int, n: int, delta=0.05):
    """Lower bound on the true hit rate that holds with 95% confidence (Hoeffding). Go if it's above 50%."""
    if not n:
        return None
    p = hits / n
    lb = p - math.sqrt(math.log(1 / delta) / (2 * n))
    return {"n": n, "hit_rate": round(p, 3), "lower_bound": round(lb, 3), "go": bool(lb > 0.5),
            "n_needed_if_rate_holds": (None if p <= 0.5 else int(math.ceil(math.log(1 / delta) / (2 * (p - 0.5) ** 2))))}


def direction_test(out_df: pd.DataFrame, df: pd.DataFrame, use="created", perms=2000):
    """Signed forward return of chunks vs the same markets/expiries on random days (permutation test).
    Chunks that start in the same market, side and day count once (they're usually one position)."""
    px, days, _ = und_table(df)
    res = {}
    col_d = "created" if use == "created" else "first_notable"
    base = out_df.dropna(subset=[col_d]).copy()
    base = base.drop_duplicates(subset=["asset", "cp", col_d])
    for h in HORIZONS:
        k = f"sret{h}" if use == "created" else f"nsret{h}"
        sub = base.dropna(subset=[k])
        n = len(sub)
        if n < 5:
            res[h] = {"n": n, "note": "too few chunks with enough days after them"}
            continue
        obs = float(sub[k].mean())
        hits = int((sub[k] > 0).sum())
        # null: same chunks (market, expiry, direction), entry day drawn at random from that market's days
        pools = {}
        for r in sub.itertuples():
            key = (r.asset, r.expiry)
            if key not in pools:
                vals = [fwd(px, days, r.asset, r.expiry, d, h) for d in days[r.asset]]
                pools[key] = np.array([v for v in vals if v is not None])
        sims = np.empty(perms)
        draws = [(pools[(r.asset, r.expiry)], r.dir) for r in sub.itertuples()]
        for i in range(perms):
            sims[i] = np.mean([RNG.choice(p) * dr for p, dr in draws if len(p)])
        p_val = float((np.sum(sims >= obs) + 1) / (perms + 1))
        res[h] = {"n": n, "mean_signed_ret": round(obs * 100, 3), "random_days_mean": round(float(sims.mean()) * 100, 3),
                  "hits": hits, "hit_rate": round(hits / n, 3), "p_value": round(p_val, 3), "hoeffding": hoeffding(hits, n)}
    return res


# ----------------------------------------------------------------------------
# credit spread test (Jake: capture premium, hedge the risk)
# ----------------------------------------------------------------------------
def _spread(df_idx, asset, expiry, d, d_exit, direction, F):
    """Sell a 1-bin out-of-the-money option, buy one 2 bins out, on the side the chunk agrees with:
    bullish chunk -> put credit spread below the price; bearish -> call credit spread above."""
    bw = ASSETS[asset]["bin_pct"] / 100
    cp = "P" if direction > 0 else "C"
    chain = df_idx.get((asset, expiry, cp, d))
    chain_x = df_idx.get((asset, expiry, cp, d_exit))
    if chain is None or chain_x is None:
        return None
    ks = np.array(sorted(chain.keys()))
    if direction > 0:
        k1 = ks[np.argmin(np.abs(ks - F * (1 - bw)))]
        k2 = ks[np.argmin(np.abs(ks - F * (1 - 2 * bw)))]
        if k2 >= k1:
            return None
    else:
        k1 = ks[np.argmin(np.abs(ks - F * (1 + bw)))]
        k2 = ks[np.argmin(np.abs(ks - F * (1 + 2 * bw)))]
        if k2 <= k1:
            return None
    if k1 not in chain_x or k2 not in chain_x:
        return None
    credit = chain[k1] - chain[k2]
    close = chain_x[k1] - chain_x[k2]
    width = abs(k1 - k2)
    risk = width - credit
    if credit <= 0 or risk <= 0:
        return None
    return {"k1": float(k1), "k2": float(k2), "credit": float(credit), "pnl": float(credit - close), "ror": float((credit - close) / risk)}


def spread_test(chunks: dict, df: pd.DataFrame, hold=10, perms=2000, only=None):
    real = df[(df["est"] == 0) & df["settle"].notna()]
    idx = defaultdict(dict)
    for r in real[["asset", "expiry", "cp", "date", "strike", "settle"]].itertuples(index=False):
        idx[(r.asset, r.expiry, r.cp, r.date)][r.strike] = r.settle
    px, days, _ = und_table(df)

    def trade(asset, expiry, d, direction):
        ds = days[asset]
        if d not in ds:
            return None
        i = ds.index(d) + 1                        # enter the morning after the OI is known
        if i >= len(ds):
            return None
        j = min(i + hold, len(ds) - 1)
        while j > i and (expiry - ds[j]).days < 3:  # don't hold into expiry week
            j -= 1
        if j <= i or (expiry - ds[i]).days < 15:
            return None
        F = px.get((asset, expiry, ds[i]))
        if not F:
            return None
        t = _spread(idx, asset, expiry, ds[i], ds[j], direction, F)
        if t:
            t["held"] = j - i
        return t

    agree, fade, base_pool = [], [], defaultdict(list)
    seen = set()
    for c in chunks.values():
        if (only is not None and c["id"] not in only) or c.get("preexisting"):
            continue
        d0 = c["created"] if only is None else (c.get("notable_days") or [c["created"]])[0]
        key = (c["asset"], c["cp"], c["expiry"], d0)
        if key in seen:
            continue
        seen.add(key)
        t = trade(c["asset"], c["expiry"], d0, chunk_dir(c))
        if t:
            agree.append({"id": c["id"], **t})
            k = (c["asset"], c["expiry"], chunk_dir(c))
            if k not in base_pool:
                base_pool[k] = [x for x in (trade(c["asset"], c["expiry"], d, chunk_dir(c)) for d in days[c["asset"]]) if x]
        f = trade(c["asset"], c["expiry"], d0, -chunk_dir(c))
        if f:
            fade.append({"id": c["id"], **f})
    if len(agree) < 5:
        return {"n": len(agree), "note": "too few trades with prices on both days"}
    obs = float(np.mean([t["ror"] for t in agree]))
    keys = [(chunks[t["id"]]["asset"], chunks[t["id"]]["expiry"], chunk_dir(chunks[t["id"]])) for t in agree]
    sims = np.empty(perms)
    for i in range(perms):
        sims[i] = np.mean([RNG.choice(base_pool[k])["ror"] for k in keys if base_pool[k]])
    wins = sum(t["pnl"] > 0 for t in agree)
    return {"n": len(agree), "hold_days": hold,
            "mean_return_on_risk": round(obs * 100, 2), "random_days_mean": round(float(sims.mean()) * 100, 2),
            "p_value": round(float((np.sum(sims >= obs) + 1) / (perms + 1)), 3),
            "win_rate": round(wins / len(agree), 3), "hoeffding": hoeffding(wins, len(agree)),
            "fade_mean_return_on_risk": round(float(np.mean([t["ror"] for t in fade])) * 100, 2) if fade else None,
            "trades": agree}


# ----------------------------------------------------------------------------
# magnet: does price end near the chunk at expiry?
# ----------------------------------------------------------------------------
def magnet_test(chunks: dict, df: pd.DataFrame):
    px, days, _ = und_table(df)
    real = df[df["est"] == 0]
    strikes = real.groupby(["asset", "expiry", "cp", "date"])["strike"].apply(lambda s: np.array(sorted(s))).to_dict()
    rows = []
    for c in chunks.values():
        ds = days[c["asset"]]
        last_before = [d for d in ds if d <= c["expiry"]]
        if not last_before or c["expiry"] > ds[-1] or c["created"] not in ds:
            continue
        dT = last_before[-1]
        F0, FT = px.get((c["asset"], c["expiry"], c["created"])), px.get((c["asset"], c["expiry"], dT))
        if not F0 or not FT:
            continue
        K = float(np.mean(c["strikes"]))
        d0, d1 = abs(F0 / K - 1), abs(FT / K - 1)
        ks = strikes.get((c["asset"], c["expiry"], c["cp"], c["created"]), np.array([]))
        near = [k for k in ks if abs(abs(F0 / k - 1) - d0) <= max(0.2 * d0, 0.002)]
        base = float(np.mean([abs(FT / k - 1) < abs(F0 / k - 1) for k in near])) if near else None
        rows.append({"id": c["id"], "closer": d1 < d0, "base_rate": base})
    if len(rows) < 3:
        return {"n": len(rows), "note": "only a few chunks have expired inside the data so far"}
    b = [r["base_rate"] for r in rows if r["base_rate"] is not None]
    return {"n": len(rows), "chunk_closer_rate": round(float(np.mean([r["closer"] for r in rows])), 3),
            "comparable_strikes_rate": round(float(np.mean(b)), 3) if b else None, "rows": rows}


# ----------------------------------------------------------------------------
# events
# ----------------------------------------------------------------------------
def event_cards(chunks: dict, df: pd.DataFrame, mkt: pd.DataFrame, cut):
    px, days, front = und_table(df)
    all_days = sorted(set(df[df["est"] == 0]["date"]))
    m = mkt.set_index(["asset", "date"])
    cards = []
    for ev in EVENTS:
        e = pd.Timestamp(ev["date"]).date()
        card = {k: ev[k] for k in ("id", "date", "title", "what", "expect", "source", "kind")}
        if not all_days or e < all_days[0] or e > all_days[-1]:
            card["status"] = "outside the data (needs the event pull)"
            cards.append(card)
            continue
        i = next(j for j, d in enumerate(all_days) if d >= e)
        before = all_days[max(0, i - LOOKBACK): i]
        if len(before) < 3:
            card["status"] = "too close to the start of the data"
            cards.append(card)
            continue
        card["status"] = "tested"
        card["window"] = [before[0].isoformat(), before[-1].isoformat()]
        markets = {}
        for a in sorted(set(df["asset"])):
            ad = days.get(a, [])
            info = {"expect": ev["expect"].get(a)}
            built = []
            for c in chunks.values():
                if c["asset"] != a:
                    continue
                grew_days = [x[0] for k_, x in enumerate(c["series"]) if x[1] is not None and not x[2] and x[0] in before
                             and (x[0] == c["created"] or (k_ and c["series"][k_ - 1][1] is not None and x[1] > c["series"][k_ - 1][1]))]
                if not grew_days:
                    continue
                st = max([x[3] for x in c["series"] if x[0] in before and x[3] is not None] or [0])
                inside = [x[1] for x in c["series"] if x[0] in before and x[1] is not None and not x[2]]
                new_in_window = c["created"] in before
                built.append({"id": c["id"], "dir": chunk_dir(c), "created": c["created"].isoformat(),
                              "new_in_window": new_in_window,
                              "days_before": len([d for d in before if d >= c["created"]]) if new_in_window else None,
                              "added": float(inside[-1] - inside[0]) if len(inside) > 1 else None,
                              "strength": round(st, 2), "notable": bool(cut is not None and st >= cut),
                              "against": any(t[0] == "against" for t in c["tags"]),
                              "hit": (ev["expect"].get(a) == chunk_dir(c)) if ev["expect"].get(a) else None})
            built.sort(key=lambda b: -b["strength"])
            info["chunks"] = built[:8]
            info["n_built"] = len(built)
            info["n_notable"] = sum(b["notable"] for b in built)
            exp = ev["expect"].get(a)
            if exp:
                strong = [b for b in built if b["strength"] >= 2.5]
                info["pointing_right"] = sum(b["dir"] == exp for b in strong)
                info["pointing_wrong"] = sum(b["dir"] != exp for b in strong)
            info["storm_days"] = [d.isoformat() for d in before if (a, d) in m.index and bool(m.loc[(a, d), "storm"])]
            info["diverge_days"] = [d.isoformat() for d in before if (a, d) in m.index and bool(m.loc[(a, d), "diverge"])]
            leans = [float(m.loc[(a, d), "lean"]) for d in before if (a, d) in m.index and m.loc[(a, d), "lean"] == m.loc[(a, d), "lean"]]
            info["lean"] = round(float(np.mean(leans)), 3) if leans else None
            # what happened: front futures from the last close before the event to 1 and 5 days after
            fr = front.get(a, {})
            if before[-1] in fr:
                after = [d for d in ad if d >= e]
                p0 = fr[before[-1]]
                for h, key in ((0, "move_1d"), (4, "move_5d")):
                    if len(after) > h and after[h] in fr:
                        info[key] = round((fr[after[h]] / p0 - 1) * 100, 2)
            markets[a] = info
        card["markets"] = markets
        cards.append(card)
    return cards


def flow_rule_test(chunks: dict, df: pd.DataFrame, cls: dict):
    """The quiet/loud rule: credit spread WITH quiet builds (OI grew while vol eased) and AGAINST loud builds
    (OI grew while someone paid up). Found after looking at this data, so it's a lead, not proof: it is checked
    on each half of the data separately too."""
    import copy
    rule = {}
    for cid, (side, _) in cls.items():
        if side == "quiet":
            rule[cid] = chunks[cid]
        elif side == "loud":
            c = copy.copy(chunks[cid])
            c["cp"] = "P" if c["cp"] == "C" else "C"       # flipping the side = trading against it
            rule[cid] = c
    if not rule:
        return {"note": "no quiet or loud builds yet"}
    dates = sorted({c["created"] for c in chunks.values()})
    mid = dates[len(dates) // 2]
    res = {"all": spread_test(rule, df)}
    res["first_half"] = spread_test({k: v for k, v in rule.items() if v["created"] < mid}, df)
    res["second_half"] = spread_test({k: v for k, v in rule.items() if v["created"] >= mid}, df)
    for v in res.values():
        v.pop("trades", None)
    res["split_date"] = mid.isoformat()
    res["n_quiet"] = sum(1 for s_, _ in cls.values() if s_ == "quiet")
    res["n_loud"] = sum(1 for s_, _ in cls.values() if s_ == "loud")
    return res


def vol_test(chunks: dict, df: pd.DataFrame, ids=None, h=10, perms=2000):
    """Idea #3: do chunks predict THAT something happens rather than which way? After a chunk appears, compare how
    much the future actually moved over the next h trading days (realized vol) with what at-the-money options
    priced in that morning (implied vol, backed out of settles). Ratio > 1 = moved more than priced."""
    import flow
    d = flow.add_iv(df) if "iv_bs" not in df else df
    px, days, _ = und_table(df)
    real = d[(d["est"] == 0) & (d["bucket"].abs() <= 1) & d["iv_bs"].notna()]
    atm = real.groupby(["asset", "expiry", "date"])["iv_bs"].median().to_dict()

    def ratio(asset, expiry, day):
        ds = days.get(asset, [])
        if day not in ds:
            return None
        i = ds.index(day) + 1
        if i + h >= len(ds):
            return None
        p = [px.get((asset, expiry, x)) for x in ds[i:i + h + 1]]
        if any(v is None or v != v for v in p):
            return None
        rv = float(np.sqrt(np.mean(np.diff(np.log(p)) ** 2) * 252))
        iv = atm.get((asset, expiry, ds[i]))
        return rv / iv if iv and iv == iv and iv > 0 else None

    ids = list(chunks) if ids is None else list(ids)
    obs = [x for x in (ratio(chunks[i]["asset"], chunks[i]["expiry"], chunks[i]["created"]) for i in ids
                       if not chunks[i].get("preexisting")) if x]
    if len(obs) < 5:
        return {"n": len(obs), "note": "too few chunks with enough days after them"}
    pool = []
    for a, ds in days.items():
        for e in sorted({c["expiry"] for c in chunks.values() if c["asset"] == a}):
            pool += [x for x in (ratio(a, e, day) for day in ds) if x]
    pool = np.array(pool)
    sims = np.array([RNG.choice(pool, len(obs)).mean() for _ in range(perms)])
    m = float(np.mean(obs))
    return {"n": len(obs), "days": h, "after_chunk": round(m, 3), "random_days": round(float(pool.mean()), 3),
            "p_value": round(float((np.sum(sims >= m) + 1) / (perms + 1)), 3)}


SIGNALS = {
    "strength": "Build strength", "size_shock": "Had a size shock", "vol_paid_up": "Loud (vol paid up while it built)",
    "crowd_agrees": "Agrees with the crowd's lean", "divergence": "Divergence flag", "against_tide": "Against-the-tide flag",
    "storm_standout": "Stood out in a storm", "storm_noise": "Storm noise", "confirmed_elsewhere": "Same bet in other markets",
    "steady": "Steady build", "one_day_spike": "One-day spike", "sched_event": "Expires after FOMC/CPI/OPEC",
    "spread_pair": "Looks like a spread", "off_curve": "How far off the curve", "size_usd": "Size ($ notional)",
    "days_to_expiry": "Days to expiry", "dist_from_money": "Distance from the price", "riskon_side": "Risk-on side (vs risk-off)",
}
OUTCOMES = {"y_move": "Price moved its way (10d)", "y_vol": "Moved more than options priced (10d)", "y_spread": "Credit spread with it (P&L)"}


def signal_table(chunks: dict, df: pd.DataFrame, mkt: pd.DataFrame, cls: dict | None):
    """One row per chunk (left out: ones already there when the data starts): every signal, and three outcomes."""
    import flow
    d = flow.add_iv(df)
    px, days, _ = und_table(df)
    real = d[(d["est"] == 0) & (d["bucket"].abs() <= 1) & d["iv_bs"].notna()]
    atm = real.groupby(["asset", "expiry", "date"])["iv_bs"].median().to_dict()
    sp = spread_test(chunks, df, perms=10)
    ror = {t["id"]: t["ror"] for t in sp.get("trades", [])}
    rows = []
    for cid, c in chunks.items():
        if c.get("preexisting"):
            continue
        tg = {t[0] for t in c["tags"]}
        dirn = chunk_dir(c)
        ret = vr = None
        ds = days.get(c["asset"], [])
        if c["created"] in ds:
            i = ds.index(c["created"]) + 1
            if i + 10 < len(ds):
                p = [px.get((c["asset"], c["expiry"], x)) for x in ds[i:i + 11]]
                if all(v is not None and v == v for v in p):
                    ret = p[-1] / p[0] - 1
                    iv = atm.get((c["asset"], c["expiry"], ds[i]))
                    if iv and iv == iv and iv > 0:
                        vr = float(np.sqrt(np.mean(np.diff(np.log(p)) ** 2) * 252)) / iv
        rows.append({
            "id": cid, "created": c["created"], "asset": c["asset"],
            "strength": max([x[3] for x in c["series"] if x[3] is not None] or [0]),
            "size_shock": int(bool(c.get("shock_days"))),
            "vol_paid_up": (cls or {}).get(cid, (None, None))[1] if cls and cls.get(cid, (None, None))[1] is not None else np.nan,
            "crowd_agrees": (c.get("lean") or 0) * ASSETS[c["asset"]]["risk_on"] * dirn,
            "divergence": int("diverge" in tg), "against_tide": int("against" in tg), "storm_standout": int("standout" in tg),
            "storm_noise": int("stormnoise" in tg), "confirmed_elsewhere": int("cross" in tg), "steady": int("steady" in tg),
            "one_day_spike": int("spike" in tg), "sched_event": int("event" in tg), "spread_pair": int("spread" in tg),
            "off_curve": math.log(max(c["off_at_open"], 1)), "size_usd": math.log10(max(c.get("peak_usd", 1), 1)),
            "days_to_expiry": (c["expiry"] - c["created"]).days, "dist_from_money": abs(c["m_center"]),
            "riskon_side": ASSETS[c["asset"]]["risk_on"] * dirn,
            "y_move": None if ret is None else ret * dirn, "y_vol": vr, "y_spread": ror.get(cid)})
    return pd.DataFrame(rows)


def signal_map(T: pd.DataFrame, perms=500):
    """Rank correlation of every signal with every outcome (permutation p-values), which signals overlap, and
    the combination test: fit a simple combined score (ridge regression) on one half of the dates, score the
    other half it never saw, then swap. If combining is real it holds on the unseen half."""
    from scipy.stats import spearmanr
    feats = list(SIGNALS)
    corr = {}
    for f in feats:
        corr[f] = {}
        for y in OUTCOMES:
            s = T[[f, y]].dropna()
            if len(s) < 15 or s[f].nunique() < 2:
                corr[f][y] = None
                continue
            r = float(spearmanr(s[f], s[y]).statistic)
            sims = np.array([spearmanr(RNG.permutation(s[f].values), s[y]).statistic for _ in range(perms)])
            corr[f][y] = {"rho": round(r, 3), "p": round(float((np.sum(np.abs(sims) >= abs(r)) + 1) / (perms + 1)), 3), "n": len(s)}
    C = T[feats].corr(method="spearman")
    overlap = [[a, b, round(float(C.loc[a, b]), 2)] for i, a in enumerate(feats) for b in feats[i + 1:]
               if C.loc[a, b] == C.loc[a, b] and abs(C.loc[a, b]) >= 0.3]
    dates = sorted(T["created"].unique())
    mid = dates[len(dates) // 2]
    comb = {}
    for y in OUTCOMES:
        S = T.dropna(subset=[y]).copy()
        S[feats] = S[feats].fillna(0)
        outs = []
        for name, tr, te in (("train early, test late", S["created"] < mid, S["created"] >= mid),
                             ("train late, test early", S["created"] >= mid, S["created"] < mid)):
            A, B = S[tr], S[te]
            if len(A) < 20 or len(B) < 20:
                continue
            mu, sd = A[feats].mean(), A[feats].std().replace(0, 1).fillna(1)
            XA, XB = ((A[feats] - mu) / sd).values, ((B[feats] - mu) / sd).values
            ya = A[y].values - A[y].values.mean()
            w = np.linalg.solve(XA.T @ XA + 5.0 * np.eye(len(feats)), XA.T @ ya)
            pred = XB @ w
            r = float(spearmanr(pred, B[y]).statistic)
            sims = np.array([spearmanr(RNG.permutation(pred), B[y]).statistic for _ in range(1000)])
            hi, lo = np.quantile(pred, 2 / 3), np.quantile(pred, 1 / 3)
            outs.append({"split": name, "n_train": int(len(A)), "n_test": int(len(B)), "rank_corr": round(r, 3),
                         "p": round(float((np.sum(sims >= r) + 1) / 1001), 3),
                         "top_third": round(float(B[y].values[pred >= hi].mean()), 4),
                         "bottom_third": round(float(B[y].values[pred <= lo].mean()), 4),
                         "top_weights": [[f, round(float(x), 3)] for f, x in sorted(zip(feats, w), key=lambda t: -abs(t[1]))[:4]]})
        comb[y] = outs
    # robustness of the crowd effect: inside risk-on and risk-off chunks separately, and market by market
    crowd = {}
    for g, s in T.groupby("riskon_side"):
        t = s[["crowd_agrees", "y_spread"]].dropna()
        if len(t) >= 15:
            crowd["risk-on chunks" if g > 0 else "risk-off chunks"] = round(float(spearmanr(t["crowd_agrees"], t["y_spread"]).statistic), 3)
    for a, s in T.groupby("asset"):
        t = s[["crowd_agrees", "y_spread"]].dropna()
        if len(t) >= 8:
            crowd[a] = round(float(spearmanr(t["crowd_agrees"], t["y_spread"]).statistic), 3)
    return {"signals": SIGNALS, "outcomes": OUTCOMES, "corr": corr, "overlap": overlap, "combined": comb,
            "split_date": mid.isoformat(), "crowd_check": crowd, "n": int(len(T))}


def run_all(out: dict, cls: dict | None = None) -> dict:
    df, mkt, chunks = out["_df"], out["_mkt"], out["_chunks"]
    cut = out["focus"]["cut"]
    od = outcomes(chunks, df, cut)
    focus_ids = set(out["focus"]["views"]["0"]["shown"])
    res = {
        "label": "Preliminary: %d trading days of data. Enough to check the engine, not to prove the thesis." % len(set(df[df["est"] == 0]["date"])),
        "direction_all": direction_test(od, df, "created"),
        "direction_notable": direction_test(od[od["id"].isin(focus_ids)], df, "first_notable"),
        "spread_all": spread_test(chunks, df),
        "spread_notable": spread_test(chunks, df, only=focus_ids),
        "magnet": magnet_test(chunks, df),
        "events": event_cards(chunks, df, mkt, cut),
    }
    if cls:
        res["flow_rule"] = flow_rule_test(chunks, df, cls)
    T = signal_table(chunks, df, mkt, cls)
    res["signal_map"] = signal_map(T)
    res["vol_all"] = vol_test(chunks, df)
    res["vol_focus"] = vol_test(chunks, df, focus_ids)
    if cls:
        res["vol_quiet"] = vol_test(chunks, df, [k for k, v in cls.items() if v[0] == "quiet"])
        res["vol_loud"] = vol_test(chunks, df, [k for k, v in cls.items() if v[0] == "loud"])
    return res, od

"""Per-timeframe SMC/ICT analysis. Every call sees only the candles of ONE timeframe (closed candles only)."""
from datetime import datetime, timezone

PROFILES = {  # independent tuning per timeframe
    "1m":  {"pivot": 2, "fvg_min": 0.15, "disp": 1.0, "fresh": 30},
    "5m":  {"pivot": 3, "fvg_min": 0.12, "disp": 1.2, "fresh": 30},
    "15m": {"pivot": 3, "fvg_min": 0.10, "disp": 1.2, "fresh": 30},
    "1h":  {"pivot": 3, "fvg_min": 0.10, "disp": 1.2, "fresh": 30},
}
MIN_CANDLES = 80


def _atr_series(rows, n=14):
    tr = []
    for i, r in enumerate(rows):
        pc = rows[i - 1]["close"] if i else r["close"]
        tr.append(max(r["high"] - r["low"], abs(r["high"] - pc), abs(r["low"] - pc)))
    out, s = [], 0.0
    for i, t in enumerate(tr):
        s += t
        if i >= n:
            s -= tr[i - n]
        out.append(s / min(i + 1, n))
    return out


def find_pivots(rows, k):
    highs, lows = [], []
    for i in range(k, len(rows) - k):
        h, l = rows[i]["high"], rows[i]["low"]
        if all(h > rows[j]["high"] for j in range(i - k, i)) and all(h >= rows[j]["high"] for j in range(i + 1, i + k + 1)):
            highs.append((i, h))
        if all(l < rows[j]["low"] for j in range(i - k, i)) and all(l <= rows[j]["low"] for j in range(i + 1, i + k + 1)):
            lows.append((i, l))
    return highs, lows


def alternate(highs, lows):
    """Merge pivots into a strictly alternating high/low sequence (keeps the more extreme of consecutive same-type)."""
    seq = sorted([(i, p, "H") for i, p in highs] + [(i, p, "L") for i, p in lows])
    out = []
    for item in seq:
        if out and out[-1][2] == item[2]:
            if (item[2] == "H" and item[1] > out[-1][1]) or (item[2] == "L" and item[1] < out[-1][1]):
                out[-1] = item
        else:
            out.append(item)
    return out


def structure(rows, highs, lows, k):
    """Walk candles forward. A close beyond the latest unbroken swing is BOS if it continues the trend, CHoCH if it reverses it."""
    hi_at = {i + k: (i, p) for i, p in highs}   # a pivot is only known k candles later
    lo_at = {i + k: (i, p) for i, p in lows}
    trend, cur_h, cur_l, events = 0, None, None, []
    for n, r in enumerate(rows):
        if n in hi_at:
            cur_h = hi_at[n]
        if n in lo_at:
            cur_l = lo_at[n]
        c = r["close"]
        if cur_h and c > cur_h[1]:
            events.append({"kind": "BOS" if trend >= 0 else "CHoCH", "dir": "bull", "index": n, "time": r["time"],
                           "level": cur_h[1], "level_index": cur_h[0]})
            trend, cur_h = 1, None
        elif cur_l and c < cur_l[1]:
            events.append({"kind": "BOS" if trend <= 0 else "CHoCH", "dir": "bear", "index": n, "time": r["time"],
                           "level": cur_l[1], "level_index": cur_l[0]})
            trend, cur_l = -1, None
    return trend, events


def _overlap(a_lo, a_hi, b_lo, b_hi):
    return max(0.0, min(a_hi, b_hi) - max(a_lo, b_lo))


def build_order_blocks(rows, events, atr, disp, price):
    n = len(rows)
    obs = []
    for ev in events[-12:]:
        a, b, bull = ev["level_index"], ev["index"], ev["dir"] == "bull"
        if n - b > 200 or b <= a:
            continue
        seg = range(a, b + 1)
        o = min(seg, key=lambda j: rows[j]["low"]) if bull else max(seg, key=lambda j: rows[j]["high"])
        biggest = max(abs(rows[j]["close"] - rows[j]["open"]) for j in range(o + 1, b + 1)) if o < b else 0
        if biggest < disp * atr[b]:
            continue   # no displacement -> not an order block
        cands = [j for j in range(max(a, o - 2), min(b, o + 3))
                 if (rows[j]["close"] < rows[j]["open"]) == bull and rows[j]["close"] != rows[j]["open"]]
        if not cands:
            continue
        j = min(cands, key=lambda x: rows[x]["low"]) if bull else max(cands, key=lambda x: rows[x]["high"])
        lo, hi = rows[j]["low"], rows[j]["high"]
        if hi - lo > 2.5 * atr[j]:   # oversized candle: use the body on the inner side
            if bull:
                hi = max(rows[j]["open"], rows[j]["close"])
            else:
                lo = min(rows[j]["open"], rows[j]["close"])
        valid, entered = True, False
        for m in range(b + 1, n):
            c = rows[m]
            if (bull and c["close"] < lo) or (not bull and c["close"] > hi):
                valid = False
                break
            if c["low"] <= hi and c["high"] >= lo and m < n - 1:
                entered = True
        if not valid or entered:
            continue   # invalidated (closed through) or already mitigated
        obs.append({"type": "Bullish OB" if bull else "Bearish OB", "dir": ev["dir"], "low": round(lo, 2), "high": round(hi, 2),
                    "time": rows[j]["time"], "index": j, "break": ev["kind"], "confluence": False})
    obs.sort(key=lambda z: -z["index"])
    kept = []
    for z in obs:   # newest first; drop zones overlapping an already-kept zone of the same direction
        if any(k["dir"] == z["dir"] and _overlap(k["low"], k["high"], z["low"], z["high"]) > 0 for k in kept):
            continue
        if sum(1 for k in kept if k["dir"] == z["dir"]) >= 2:
            continue
        kept.append(z)
    return kept


def build_fvgs(rows, atr, fvg_min, price):
    n = len(rows)
    out = []
    for i in range(max(2, n - 150), n):
        a, b, c = rows[i - 2], rows[i - 1], rows[i]
        size_ref = atr[i]
        for bull in (True, False):
            if bull:
                lo, hi = a["high"], c["low"]
                ok = hi > lo and b["close"] > b["open"]
            else:
                lo, hi = c["high"], a["low"]
                ok = hi > lo and b["close"] < b["open"]
            if not ok or (hi - lo) < fvg_min * size_ref or abs(b["close"] - b["open"]) < 0.5 * size_ref:
                continue
            orig, valid, touched = hi - lo, True, False
            for m in range(i + 1, n):
                r = rows[m]
                if bull:
                    if r["close"] < lo:
                        valid = False
                        break
                    if r["low"] < hi:
                        hi, touched = r["low"], True
                else:
                    if r["close"] > hi:
                        valid = False
                        break
                    if r["high"] > lo:
                        lo, touched = r["high"], True
                if hi - lo < 0.3 * orig:
                    valid = False
                    break
            if valid:
                out.append({"type": "Bullish FVG" if bull else "Bearish FVG", "dir": "bull" if bull else "bear",
                            "low": round(lo, 2), "high": round(hi, 2), "time": b["time"], "index": i - 1, "partial": touched})
    out.sort(key=lambda z: -z["index"])
    kept = []
    for z in out:
        if any(k["dir"] == z["dir"] and _overlap(k["low"], k["high"], z["low"], z["high"]) > 0 for k in kept):
            continue
        kept.append(z)
    res = []
    for d in ("bull", "bear"):
        side = sorted([z for z in kept if z["dir"] == d], key=lambda z: abs((z["low"] + z["high"]) / 2 - price))[:3]
        res += side
    return sorted(res, key=lambda z: z["index"])


def liquidity_and_sweeps(rows, highs, lows, atr, close):
    """Unswept swing highs/lows are liquidity pools; a wick through one that closes back inside is a sweep."""
    n = len(rows)
    tol = 0.15 * atr[-1]
    sweeps, bsl_pool, ssl_pool = [], [], []
    for side, pivs in (("H", highs), ("L", lows)):
        for i, p in pivs:
            if n - i > 300:
                continue
            first = None
            for m in range(i + 1, n):
                if (side == "H" and rows[m]["high"] > p) or (side == "L" and rows[m]["low"] < p):
                    first = m
                    break
            if first is None:
                (bsl_pool if side == "H" else ssl_pool).append((i, p))
                continue
            r = rows[first]
            if first - i <= 1:
                continue
            if side == "H" and r["close"] <= p and r["high"] - p >= 0.02 * atr[first]:
                sweeps.append({"type": "BSL sweep", "level": round(p, 2), "extreme": round(r["high"], 2), "index": first, "time": r["time"]})
            if side == "L" and r["close"] >= p and p - r["low"] >= 0.02 * atr[first]:
                sweeps.append({"type": "SSL sweep", "level": round(p, 2), "extreme": round(r["low"], 2), "index": first, "time": r["time"]})
    best = {}
    for s in sweeps:   # one sweep per candle and side: keep the deepest
        key = (s["index"], s["type"])
        if key not in best or abs(s["extreme"] - s["level"]) > abs(best[key]["extreme"] - best[key]["level"]):
            best[key] = s
    sweeps = sorted(best.values(), key=lambda s: s["index"])

    def cluster(pool, above):
        lv = sorted(pool, key=lambda x: x[1])
        groups = []
        for i, p in lv:
            if groups and abs(p - groups[-1][-1][1]) <= tol:
                groups[-1].append((i, p))
            else:
                groups.append([(i, p)])
        res = []
        for g in groups:
            price = max(p for _, p in g) if above else min(p for _, p in g)
            res.append({"price": round(price, 2), "equal": len(g) > 1, "count": len(g), "time": rows[max(i for i, _ in g)]["time"]})
        return res

    bsl = sorted([z for z in cluster(bsl_pool, True) if z["price"] > close], key=lambda z: z["price"])[:3]
    ssl = sorted([z for z in cluster(ssl_pool, False) if z["price"] < close], key=lambda z: -z["price"])[:3]
    return bsl, ssl, sweeps


def dealing_range(rows, alt, close, atr_last):
    """Current dealing range = latest swing high & low, extended by any newer extreme (live leg)."""
    hs = [x for x in alt if x[2] == "H"]
    ls = [x for x in alt if x[2] == "L"]
    if not hs or not ls:
        return None, None
    hi_i, hi_p = hs[-1][0], hs[-1][1]
    lo_i, lo_p = ls[-1][0], ls[-1][1]
    n = len(rows)
    for m in range(hi_i + 1, n):
        if rows[m]["high"] > hi_p:
            hi_p, hi_i = rows[m]["high"], m
    for m in range(lo_i + 1, n):
        if rows[m]["low"] < lo_p:
            lo_p, lo_i = rows[m]["low"], m
    rng = hi_p - lo_p
    if rng < 1.5 * atr_last:
        return None, None
    eq = (hi_p + lo_p) / 2
    band = 0.05 * rng
    dealing = "EQUILIBRIUM" if abs(close - eq) <= band else ("DISCOUNT" if close < eq else "PREMIUM")
    up_leg = lo_i < hi_i
    if up_leg:   # retrace down from the high: long OTE
        ote = {"direction": "long", "low": hi_p - 0.79 * rng, "high": hi_p - 0.62 * rng, "mid": hi_p - 0.705 * rng}
    else:        # retrace up from the low: short OTE
        ote = {"direction": "short", "low": lo_p + 0.62 * rng, "high": lo_p + 0.79 * rng, "mid": lo_p + 0.705 * rng}
    ote = {k: (round(v, 2) if k != "direction" else v) for k, v in ote.items()}
    rg = {"high": round(hi_p, 2), "low": round(lo_p, 2), "eq": round(eq, 2), "high_time": rows[hi_i]["time"],
          "low_time": rows[lo_i]["time"], "leg": "up" if up_leg else "down"}
    return rg, (ote, dealing)


def analyze(all_rows, tf):
    prof = PROFILES[tf]
    rows = [r for r in all_rows if r["closed"]]
    if len(rows) < MIN_CANDLES:
        raise RuntimeError(f"{tf}: not enough closed candles ({len(rows)}).")
    k = prof["pivot"]
    n = len(rows)
    atr = _atr_series(rows)
    close = rows[-1]["close"]
    highs, lows = find_pivots(rows, k)
    if len(highs) < 2 or len(lows) < 2:
        raise RuntimeError(f"{tf}: not enough swing points.")
    alt = alternate(highs, lows)
    trend, events = structure(rows, highs, lows, k)
    obs = build_order_blocks(rows, events, atr, prof["disp"], close)
    fvgs_all = build_fvgs(rows, atr, prof["fvg_min"], close)
    # FVG fully inside a same-direction order block is shown as OB confluence instead of a second box
    fvgs = []
    for f in fvgs_all:
        host = next((o for o in obs if o["dir"] == f["dir"] and _overlap(o["low"], o["high"], f["low"], f["high"]) >= 0.5 * (f["high"] - f["low"])), None)
        if host:
            host["confluence"] = True
        else:
            fvgs.append(f)
    bsl, ssl, sweeps = liquidity_and_sweeps(rows, highs, lows, atr, close)
    rg, extra = dealing_range(rows, alt, close, atr[-1])
    ote, dealing = (extra if extra else (None, None))
    fresh = prof["fresh"]
    for e in events:
        e["age"] = n - 1 - e["index"]
    for s in sweeps:
        s["age"] = n - 1 - s["index"]
    recent_ev = [e for e in events if e["age"] <= fresh]
    last_bos = next((e for e in reversed(recent_ev) if e["kind"] == "BOS"), None)
    last_choch = next((e for e in reversed(recent_ev) if e["kind"] == "CHoCH"), None)
    lab = lambda e, kind: (("Bullish " if e["dir"] == "bull" else "Bearish ") + kind) if e else "No fresh " + kind
    fresh_sw = [s for s in sweeps if s["age"] <= fresh]
    last = rows[-1]
    return {
        "tf": tf, "price": round(close, 2), "atr": round(atr[-1], 2),
        "bias": {1: "BULLISH", -1: "BEARISH", 0: "NEUTRAL"}[trend],
        "bos": lab(last_bos, "BOS"), "choch": lab(last_choch, "CHoCH"),
        "events": [{k: (round(v, 2) if k == "level" else v) for k, v in e.items()} for e in events[-6:]],
        "sweeps": sweeps[-4:], "sweep": fresh_sw[-1]["type"] if fresh_sw else "None",
        "bsl": bsl[0]["price"] if bsl else None, "ssl": ssl[0]["price"] if ssl else None,
        "bsl_levels": bsl, "ssl_levels": ssl,
        "range": rg, "midpoint": rg["eq"] if rg else None, "dealing": dealing or "N/A", "ote": ote,
        "fvgs": fvgs, "order_blocks": obs, "order_block": obs[-1] if obs else None,
        "swing_high": rg["high"] if rg else None, "swing_low": rg["low"] if rg else None,
        "last_candle": {k2: last[k2] for k2 in ("time", "open", "high", "low", "close")},
        "last_time": last["time"], "closed_count": n,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }

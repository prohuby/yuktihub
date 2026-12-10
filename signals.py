"""Rule-based BUY/SELL/WAIT signals plus a tracker that detects TP/SL hits and de-duplicates alerts."""
import json, os, threading, time, tempfile, logging

log = logging.getLogger(__name__)

# Per-timeframe signal rules. `req` HTFs must be aligned; `bonus` HTFs add score (and subtract if opposed).
CFG = {
    "1m":  {"label": "1M scalp", "req": [], "bonus": ["5m"], "break_fresh": 25, "sweep_fresh": 20, "tps": (1.0, 1.5, 2.5),
            "max_risk_atr": 3.0, "min_room_r": 1.0, "min_score": 65, "expire": 2 * 3600, "cooldown": 5 * 60},
    "5m":  {"label": "5M", "req": ["15m", "1h"], "bonus": [], "break_fresh": 30, "sweep_fresh": 30, "tps": (1.5, 2.5, 4.0),
            "max_risk_atr": 3.5, "min_room_r": 1.5, "min_score": 65, "expire": 8 * 3600, "cooldown": 15 * 60},
    "15m": {"label": "15M", "req": ["1h"], "bonus": [], "break_fresh": 30, "sweep_fresh": 30, "tps": (1.5, 2.5, 4.0),
            "max_risk_atr": 3.5, "min_room_r": 1.5, "min_score": 65, "expire": 24 * 3600, "cooldown": 45 * 60},
    "1h":  {"label": "1H", "req": [], "bonus": [], "break_fresh": 30, "sweep_fresh": 30, "tps": (1.5, 2.5, 4.0),
            "max_risk_atr": 3.5, "min_room_r": 1.5, "min_score": 65, "expire": 72 * 3600, "cooldown": 3 * 3600},
}


def _wait(tf, checks, reason, score=0, side=None):
    return {"tf": tf, "signal": "WAIT", "direction": side or "—", "confidence": score, "confidence_label": "NO VALID SETUP",
            "reason": reason, "reasons": [], "checks": checks}


def evaluate(tf, A, analyses, live_price=None):
    """Evaluate the signal for timeframe `tf` from its own analysis A (and optionally higher timeframes)."""
    cfg = CFG[tf]
    checks, score = [], 0
    chk = lambda label, ok, detail="": checks.append({"label": label, "ok": bool(ok), "detail": detail})
    if A["bias"] == "NEUTRAL":
        chk(f"{tf} market structure", False, "no BOS/CHoCH yet")
        return _wait(tf, checks, f"{tf} structure is neutral.")
    bull = A["bias"] == "BULLISH"
    side = "long" if bull else "short"
    price, atr = A["price"], A["atr"]
    word = ("Bullish", "Bearish")[0 if bull else 1]

    # 1. fresh structure break in the bias direction
    evs = [e for e in A["events"] if e["dir"] == ("bull" if bull else "bear") and e["age"] <= cfg["break_fresh"]]
    brk = evs[-1] if evs else None
    chk(f"{tf} {word.lower()} structure break (BOS/CHoCH) in last {cfg['break_fresh']} candles", brk,
        f"{brk['kind']} {brk['age']} candles ago at {brk['level']}" if brk else "none")
    if brk:
        score += 20 + (5 if brk["kind"] == "CHoCH" else 0)

    # 2. higher-timeframe alignment
    want = "BULLISH" if bull else "BEARISH"
    req_ok = True
    for h in cfg["req"]:
        ok = h in analyses and analyses[h]["bias"] == want
        req_ok = req_ok and ok
        chk(f"{h} bias {want}", ok, analyses[h]["bias"] if h in analyses else "unavailable")
        if ok:
            score += 30 // len(cfg["req"])
    for h in cfg["bonus"]:
        hb = analyses[h]["bias"] if h in analyses else "N/A"
        ok = hb == want
        chk(f"{h} bias supports (optional)", ok, hb)
        if ok:
            score += 10
        elif hb not in ("NEUTRAL", "N/A"):
            score -= 10

    # 3. dealing range: buy in discount, sell in premium
    rg = A["range"]
    eq = rg["eq"] if rg else None

    # 4. entry zone: fresh OB / unfilled FVG in the right half of the range, price touching it now
    lc = A["last_candle"]
    d = "bull" if bull else "bear"
    zones = []
    for z in A["order_blocks"]:
        if z["dir"] == d:
            zones.append(dict(z, kind="OB"))
    for z in A["fvgs"]:
        if z["dir"] == d:
            zones.append(dict(z, kind="FVG"))
    pad = 0.0
    def touching(z):
        if bull:
            return lc["low"] <= z["high"] + pad and lc["close"] >= z["low"]
        return lc["high"] >= z["low"] - pad and lc["close"] <= z["high"]
    in_half = lambda z: eq is not None and (((z["low"] + z["high"]) / 2 < eq) if bull else ((z["low"] + z["high"]) / 2 > eq))
    cand = [z for z in zones if touching(z)]
    cand_ok = [z for z in cand if in_half(z)]
    zone = None
    if cand_ok:
        zone = sorted(cand_ok, key=lambda z: (z["kind"] != "OB", -z.get("index", 0)))[0]
    chk(f"price reacting at a valid {'bullish' if bull else 'bearish'} OB/FVG", cand,
        (f"{zone['type']} {zone['low']}-{zone['high']}" if zone else
         (f"{len(cand)} zone(s) found" if cand else "no untouched zone at price")))
    chk(f"zone sits in the {'discount' if bull else 'premium'} half of the range", zone is not None,
        ("equilibrium " + str(eq)) if eq else "no dealing range")
    if zone:
        score += 10
        score += 12 if zone["kind"] == "OB" else 8
        if zone.get("confluence"):
            score += 5

    # 5. liquidity sweep (optional, adds confidence)
    sw_type = "SSL sweep" if bull else "BSL sweep"
    sw = next((s for s in reversed(A["sweeps"]) if s["type"] == sw_type and s["age"] <= cfg["sweep_fresh"]), None)
    chk(f"{'sell' if bull else 'buy'}-side liquidity sweep ({sw_type}) recently (optional)", sw,
        f"{sw['age']} candles ago, wick {sw['extreme']}" if sw else "none")
    if sw:
        score += 15

    # 6. OTE confluence (optional)
    ote = A["ote"]
    if zone and ote and ote["direction"] == side and _ov(zone, ote):
        score += 8
        chk("zone overlaps OTE (62-79%)", True, f"{ote['low']}-{ote['high']}")
    else:
        chk("zone overlaps OTE (62-79%) (optional)", False)

    mandatory = bool(brk and zone and req_ok)
    if not mandatory:
        failed = [c["label"] for c in checks if not c["ok"] and "(optional)" not in c["label"]]
        return _wait(tf, checks, "Not met: " + "; ".join(failed[:3]) if failed else "Conditions insufficient.", max(score, 0), side)

    # risk model
    buf = 0.25 * atr
    entry = price
    stop = zone["low"] - buf if bull else zone["high"] + buf
    if sw:
        stop = min(stop, sw["extreme"] - 0.1 * atr) if bull else max(stop, sw["extreme"] + 0.1 * atr)
    min_risk = 0.5 * atr
    stop = min(stop, entry - min_risk) if bull else max(stop, entry + min_risk)
    risk = abs(entry - stop)
    chk(f"stop within {cfg['max_risk_atr']} ATR", risk <= cfg["max_risk_atr"] * atr, f"risk {risk:.2f} = {risk/atr:.1f} ATR")
    tps = [entry + (1 if bull else -1) * risk * m for m in cfg["tps"]]
    liq = A["bsl_levels"] if bull else A["ssl_levels"]
    near = liq[0]["price"] if liq else None
    room_ok = near is None or abs(near - entry) >= cfg["min_room_r"] * risk
    chk(f"opposing liquidity at least {cfg['min_room_r']}R away", room_ok,
        (f"{near} = {abs(near - entry) / risk:.1f}R" if near else "no pool in range"))
    if room_ok:
        score += 5
    if live_price is not None:
        drift_ok = abs(live_price - entry) <= 0.5 * risk and ((live_price > stop) if bull else (live_price < stop))
        chk("live price still near entry and not through stop", drift_ok, f"live {live_price}")
    else:
        drift_ok = True
    if risk > cfg["max_risk_atr"] * atr or not room_ok or not drift_ok:
        failed = [c["label"] for c in checks if not c["ok"] and "(optional)" not in c["label"]]
        return _wait(tf, checks, "Not met: " + "; ".join(failed[:3]), max(score, 0), side)
    score = max(0, min(100, score))
    if score < cfg["min_score"]:
        return _wait(tf, checks, f"Confidence {score} below minimum {cfg['min_score']}.", score, side)

    reasons = [c["label"].replace(" (optional)", "") + (f" ({c['detail']})" if c["detail"] else "") for c in checks if c["ok"]]
    r = [round(abs(t - entry) / risk, 2) for t in tps]
    sig_id = f"{tf}|{side}|{zone['kind']}|{zone['time']}|{zone['low']}"
    rnd = lambda x: round(x, 2)
    return {"tf": tf, "id": sig_id, "signal": "BUY" if bull else "SELL", "direction": side.upper(),
            "mode": cfg["label"], "confidence": score, "confidence_label": "HIGH" if score >= 80 else "MEDIUM",
            "entry": rnd(entry), "entry_low": zone["low"], "entry_high": zone["high"], "stop_loss": rnd(stop),
            "target_1": rnd(tps[0]), "target_2": rnd(tps[1]), "target_3": rnd(tps[2]),
            "rr": r, "rr_text": " / ".join(f"1:{x:g}" for x in r), "risk": rnd(risk),
            "reasons": reasons, "checks": checks, "reason": "; ".join(reasons[:4]),
            "candle_time": A["last_time"]}


def _ov(z, ote):
    return min(z["high"], ote["high"]) > max(z["low"], ote["low"])


class Tracker:
    """Keeps issued signals, advances them against 1m candles, and returns Telegram messages to send."""

    def __init__(self, path=None):
        self.path = path
        self.lock = threading.Lock()
        self.records = []   # newest last
        self._load()

    def _load(self):
        if self.path and os.path.exists(self.path):
            try:
                with open(self.path) as f:
                    self.records = json.load(f).get("records", [])
            except Exception as e:  # noqa: BLE001
                log.warning("Could not load tracker state: %s", type(e).__name__)

    def _save(self):
        if not self.path:
            return
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path) or ".")
            with os.fdopen(fd, "w") as f:
                json.dump({"records": self.records[-200:]}, f)
            os.replace(tmp, self.path)
        except Exception as e:  # noqa: BLE001
            log.warning("Could not save tracker state: %s", type(e).__name__)

    def active(self, tf=None):
        return [r for r in self.records if r["status"] in ("ACTIVE", "TP1", "TP2") and (tf is None or r["tf"] == tf)]

    def process(self, signals, candles_1m, now=None):
        """Returns list of (kind, message-dict) events: NEW / TP1 / TP2 / TP3 / SL."""
        now = now or time.time()
        events = []
        with self.lock:
            for r in self.active():
                self._advance(r, candles_1m, now, events)
            for tf, s in signals.items():
                if s["signal"] not in ("BUY", "SELL"):
                    continue
                if any(r["id"] == s["id"] for r in self.records):
                    continue
                if self.active(tf):
                    continue
                last_closed = max((r.get("closed_at", 0) for r in self.records if r["tf"] == tf), default=0)
                if now - last_closed < CFG[tf]["cooldown"]:
                    continue
                rec = {k: s[k] for k in ("id", "tf", "signal", "entry", "stop_loss", "target_1", "target_2", "target_3",
                                          "confidence", "rr_text", "reasons", "entry_low", "entry_high", "mode")}
                rec.update({"status": "ACTIVE", "created": now, "last_seen_time": int(now // 60) * 60, "hits": []})
                self.records.append(rec)
                events.append(("NEW", dict(rec)))
            self._save()
        return events

    def _advance(self, r, candles, now, events):
        long = r["signal"] == "BUY"
        for c in candles:
            if c["time"] <= r["last_seen_time"]:
                continue
            r["last_seen_time"] = c["time"] if c["closed"] else r["last_seen_time"]
            sl_hit = (c["low"] <= r["stop_loss"]) if long else (c["high"] >= r["stop_loss"])
            nxt = len(r["hits"]) + 1
            tp_hit = nxt <= 3 and ((c["high"] >= r[f"target_{nxt}"]) if long else (c["low"] <= r[f"target_{nxt}"]))
            if sl_hit:   # conservative: if SL and TP are in the same candle, SL counts first
                r["status"], r["closed_at"] = "SL", now
                events.append(("SL", dict(r)))
                return
            while tp_hit and nxt <= 3:
                r["hits"].append(nxt)
                r["status"] = f"TP{nxt}"
                events.append((f"TP{nxt}", dict(r)))
                if nxt == 3:
                    r["status"], r["closed_at"] = "TP3", now
                    return
                nxt += 1
                tp_hit = (c["high"] >= r[f"target_{nxt}"]) if long else (c["low"] <= r[f"target_{nxt}"])
        if r["status"] in ("ACTIVE", "TP1", "TP2") and now - r["created"] > CFG[r["tf"]]["expire"]:
            r["status"], r["closed_at"] = ("EXPIRED" if not r["hits"] else r["status"] + "-EXPIRED"), now

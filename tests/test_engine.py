import os, sys, json, threading, http.server
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pytest
from analysis import analyze, find_pivots, structure, PROFILES
from signals import evaluate, Tracker, CFG
import notify

def mk(t, o, h, l, c, closed=True):
    return {"time": t, "open": o, "high": h, "low": l, "close": c, "volume": 1, "closed": closed}

def zigzag(tf_sec=60, n=200):
    """Deterministic uptrend with pullbacks."""
    rows, p, t = [], 100.0, 1_700_000_000
    pattern = [1.0] * 8 + [-0.8] * 5
    for i in range(n):
        d = pattern[i % len(pattern)] * (1 + (i % 3) * 0.2)
        o, c = p, p + d
        rows.append(mk(t + i * tf_sec, o, max(o, c) + 0.3, min(o, c) - 0.3, c))
        p = c
    return rows

def test_structure_bos_choch():
    rows = zigzag()
    hs, ls = find_pivots(rows, 3)
    trend, ev = structure(rows, hs, ls, 3)
    assert trend == 1 and ev and ev[0]["kind"] == "BOS" and all(e["kind"] == "BOS" for e in ev if e["dir"] == "bull")
    # reverse sharply: first bearish break of an uptrend must be CHoCH
    p = rows[-1]["close"]; t = rows[-1]["time"]
    for i in range(1, 25):
        rows.append(mk(t + i * 60, p, p + 0.2, p - 3.2, p - 3)); p -= 3
    hs, ls = find_pivots(rows, 3)
    trend, ev = structure(rows, hs, ls, 3)
    assert trend == -1 and [e for e in ev if e["dir"] == "bear"][0]["kind"] == "CHoCH"

def test_forming_candle_ignored_and_timeframes_independent():
    rows = zigzag()
    a1 = analyze(rows, "1m")
    rows2 = rows + [mk(rows[-1]["time"] + 60, 1, 1e6, 0.001, 5, closed=False)]
    a2 = analyze(rows2, "1m")
    assert a1["price"] == a2["price"] and a1["last_time"] == a2["last_time"]
    assert analyze(rows, "5m")["tf"] == "5m"

def test_fvg_detected_and_invalidated():
    rows = zigzag(n=120)
    t = rows[-1]["time"]; p = rows[-1]["close"]
    rows += [mk(t+60, p, p+0.5, p-0.2, p+0.3), mk(t+120, p+0.3, p+5, p+0.2, p+4.8), mk(t+180, p+4.8, p+6, p+2.5, p+5.8)]
    rows += [mk(t+240+i*60, p+5.8, p+6.5, p+5.5, p+6) for i in range(8)]
    a = analyze(rows, "1m")
    f = [z for z in a["fvgs"] if z["dir"] == "bull" and abs(z["low"] - (p + 0.5)) < 0.01]
    assert f and f[0]["high"] == pytest.approx(p + 2.5, abs=0.01)
    # close through the gap invalidates it
    rows.append(mk(t+900, p+6, p+6, p-1, p-0.8))
    a = analyze(rows, "1m")
    assert not [z for z in a["fvgs"] if z["dir"] == "bull" and abs(z["low"] - (p + 0.5)) < 0.01]

def test_no_overlapping_zones_same_direction():
    for tf in ("1m", "5m"):
        a = analyze(zigzag(n=400), tf)
        for key in ("fvgs", "order_blocks"):
            zs = a[key]
            for i, x in enumerate(zs):
                for y in zs[i+1:]:
                    if x["dir"] == y["dir"]:
                        assert min(x["high"], y["high"]) <= max(x["low"], y["low"])

def test_ote_and_premium_discount_math():
    a = analyze(zigzag(n=300), "5m")
    r, o = a["range"], a["ote"]
    rng = r["high"] - r["low"]
    assert r["eq"] == pytest.approx((r["high"] + r["low"]) / 2, abs=0.01)
    if r["leg"] == "up":
        assert o["direction"] == "long" and o["high"] == pytest.approx(r["high"] - .62 * rng, abs=.02) and o["low"] == pytest.approx(r["high"] - .79 * rng, abs=.02)
    else:
        assert o["direction"] == "short" and o["low"] == pytest.approx(r["low"] + .62 * rng, abs=.02)
    assert a["dealing"] == ("DISCOUNT" if a["price"] < r["eq"] - .05 * rng else "PREMIUM" if a["price"] > r["eq"] + .05 * rng else "EQUILIBRIUM")

def test_bsl_ssl_are_unswept_and_on_correct_side():
    a = analyze(zigzag(n=300), "15m")
    for z in a["bsl_levels"]: assert z["price"] > a["price"]
    for z in a["ssl_levels"]: assert z["price"] < a["price"]

def fake_analysis(bias="BULLISH", **kw):
    last = {"time": 1000, "open": 100.5, "high": 101, "low": 99.6, "close": 100.4}
    a = {"tf": "5m", "price": 100.4, "atr": 1.0, "bias": bias, "last_candle": last, "last_time": 1000,
         "events": [{"kind": "CHoCH", "dir": "bull", "age": 3, "level": 99, "time": 900, "index": 1, "level_index": 0}],
         "sweeps": [{"type": "SSL sweep", "level": 99.8, "extreme": 99.2, "age": 4, "time": 950, "index": 2}],
         "order_blocks": [{"type": "Bullish OB", "dir": "bull", "low": 99.5, "high": 100.5, "time": 800, "index": 1, "confluence": True}],
         "fvgs": [], "range": {"high": 110, "low": 95, "eq": 102.5, "leg": "up"},
         "ote": {"direction": "long", "low": 98.3, "high": 100.7, "mid": 99.5}, "bsl_levels": [{"price": 108, "equal": True}], "ssl_levels": []}
    a.update(kw); return a

def htf(bias): return {"bias": bias}

def test_buy_signal_with_reasons_and_levels():
    an = {"5m": fake_analysis(), "15m": htf("BULLISH"), "1h": htf("BULLISH")}
    s = evaluate("5m", an["5m"], an, live_price=100.4)
    assert s["signal"] == "BUY" and s["confidence"] >= 65
    assert s["stop_loss"] < s["entry"] < s["target_1"] < s["target_2"] < s["target_3"]
    assert s["rr"] == [1.5, 2.5, 4.0] and s["reasons"] and s["id"]

def test_sell_mirror():
    a = fake_analysis("BEARISH", price=99.6,
        last_candle={"time": 1000, "open": 99.5, "high": 100.4, "low": 99.0, "close": 99.6},
        events=[{"kind": "BOS", "dir": "bear", "age": 2, "level": 101, "time": 1, "index": 1, "level_index": 0}],
        sweeps=[{"type": "BSL sweep", "level": 100, "extreme": 100.8, "age": 3, "time": 1, "index": 1}],
        order_blocks=[{"type": "Bearish OB", "dir": "bear", "low": 99.0, "high": 100.2, "time": 1, "index": 1, "confluence": False}],
        range={"high": 110, "low": 90, "eq": 99.0 - 1, "leg": "down"}, bsl_levels=[], ssl_levels=[{"price": 80, "equal": False}],
        ote={"direction": "short", "low": 99, "high": 100, "mid": 99.5})
    an = {"5m": a, "15m": htf("BEARISH"), "1h": htf("BEARISH")}
    s = evaluate("5m", a, an, 99.6)
    assert s["signal"] == "SELL" and s["target_1"] < s["entry"] < s["stop_loss"]

def test_wait_when_htf_opposes_or_zone_wrong_half():
    a = fake_analysis()
    assert evaluate("5m", a, {"5m": a, "15m": htf("BEARISH"), "1h": htf("BULLISH")}, 100.4)["signal"] == "WAIT"
    a2 = fake_analysis(range={"high": 110, "low": 95, "eq": 98.0, "leg": "up"})   # zone in premium -> no buy
    assert evaluate("5m", a2, {"5m": a2, "15m": htf("BULLISH"), "1h": htf("BULLISH")}, 100.4)["signal"] == "WAIT"
    a3 = fake_analysis(bias="NEUTRAL")
    assert evaluate("5m", a3, {}, 100.4)["signal"] == "WAIT"

def test_wait_when_no_room_to_liquidity_or_price_ran():
    a = fake_analysis(bsl_levels=[{"price": 101.0, "equal": False}])
    an = {"5m": a, "15m": htf("BULLISH"), "1h": htf("BULLISH")}
    assert evaluate("5m", a, an, 100.4)["signal"] == "WAIT"
    a = fake_analysis()
    assert evaluate("5m", a, {"5m": a, "15m": htf("BULLISH"), "1h": htf("BULLISH")}, 104.0)["signal"] == "WAIT"

def test_1m_scalp_is_independent_of_other_timeframes():
    a = fake_analysis(tf="1m")
    s = evaluate("1m", a, {"1m": a}, 100.4)          # no other timeframe data at all
    assert s["signal"] == "BUY" and s["mode"] == "1M scalp" and s["rr"] == [1.0, 1.5, 2.5]
    s2 = evaluate("1m", a, {"1m": a, "5m": htf("BEARISH")}, 100.4)
    assert s2["confidence"] < s["confidence"]

def test_tracker_dedup_tp_sl_and_cooldown(tmp_path):
    an = {"5m": fake_analysis(), "15m": htf("BULLISH"), "1h": htf("BULLISH")}
    s = evaluate("5m", an["5m"], an, 100.4)
    tr = Tracker(str(tmp_path / "s.json"))
    ev = tr.process({"5m": s}, [], now=10_000)
    assert [e[0] for e in ev] == ["NEW"]
    assert tr.process({"5m": s}, [], now=10_010) == []                     # duplicate suppressed
    base = int(10_000 // 60) * 60
    c = lambda i, h, l, closed=True: {"time": base + 60 * i, "open": 100, "high": h, "low": l, "close": 100, "closed": closed}
    ev = tr.process({}, [c(1, s["target_1"] + .01, 100), c(2, s["target_2"] + .01, 100)], now=10_100)
    assert [e[0] for e in ev] == ["TP1", "TP2"]
    ev = tr.process({}, [c(3, 100.5, s["stop_loss"] - .01)], now=10_200)
    assert [e[0] for e in ev] == ["SL"]
    assert tr.process({"5m": dict(s, id="other")}, [], now=10_300) == []   # cooldown
    assert Tracker(str(tmp_path / "s.json")).records[0]["status"] == "SL"  # persisted

def test_tracker_sl_wins_when_same_candle_hits_both(tmp_path):
    an = {"5m": fake_analysis(), "15m": htf("BULLISH"), "1h": htf("BULLISH")}
    s = evaluate("5m", an["5m"], an, 100.4)
    tr = Tracker(None); tr.process({"5m": s}, [], now=10_000)
    base = int(10_000 // 60) * 60
    ev = tr.process({}, [{"time": base + 60, "open": 100, "high": s["target_3"] + 1, "low": s["stop_loss"] - 1, "close": 100, "closed": True}], now=10_100)
    assert [e[0] for e in ev] == ["SL"]

# ---- Telegram against a local mock of the Bot API ----
class _H(http.server.BaseHTTPRequestHandler):
    sent = []
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        ok = "/botGOOD/" in self.path and body.get("chat_id") != "@blocked"
        if ok: _H.sent.append(body)
        code = 200 if ok else 401
        self.send_response(code); self.end_headers()
        self.wfile.write(json.dumps({"ok": ok, "description": "Unauthorized" if not ok else ""}).encode())
    def log_message(self, *a): pass

@pytest.fixture
def tg_server(monkeypatch):
    srv = http.server.HTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(notify, "API", f"http://127.0.0.1:{srv.server_port}")
    _H.sent.clear(); yield srv; srv.shutdown()

def test_telegram_send_ok_bad_token_and_unconfigured(tg_server, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False); monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    ok, msg = notify.send("x"); assert not ok and "TELEGRAM_BOT_TOKEN" in msg
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "BAD"); monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    ok, msg = notify.send("x"); assert not ok and "invalid" in msg and "BAD" not in msg
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "GOOD")
    ok, _ = notify.send("hello"); assert ok and _H.sent[-1] == {"chat_id": "42", "text": "hello", "disable_web_page_preview": True}
    assert "GOOD" not in json.dumps(notify.status())

def test_telegram_message_formats():
    an = {"5m": fake_analysis(), "15m": htf("BULLISH"), "1h": htf("BULLISH")}
    s = evaluate("5m", an["5m"], an, 100.4)
    tr = Tracker(None); ev = tr.process({"5m": s}, [], now=10_000)
    t = notify.fmt_signal("NEW", ev[0][1], "BTCUSDT")
    for w in ("BUY", "Entry", "Stop Loss", "TP1", "TP2", "TP3", "Risk/Reward", "Reasons", "Confidence"): assert w in t
    assert "STOP LOSS HIT" in notify.fmt_signal("SL", dict(ev[0][1], hits=[]), "BTCUSDT")
    assert "TP2 HIT" in notify.fmt_signal("TP2", ev[0][1], "BTCUSDT")


# ---- Dual destination (personal chat + public channel) ----
def _two_dest(monkeypatch, channel="@yuktihub"):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "GOOD"); monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("TELEGRAM_CHANNEL_ID", channel)
    notify._delivered.clear(); notify._pending.clear()

def _rec():
    an = {"5m": fake_analysis(), "15m": htf("BULLISH"), "1h": htf("BULLISH")}
    s = evaluate("5m", an["5m"], an, 100.4)
    return Tracker(None).process({"5m": s}, [], now=10_000)[0][1]

def test_broadcast_same_message_to_both_and_dedupes(tg_server, monkeypatch):
    _two_dest(monkeypatch)
    rec = _rec(); txt = notify.fmt_signal_html("NEW", rec, "BTCUSDT")
    assert notify.broadcast("NEW:x", txt) == {"personal": True, "channel": True}
    assert notify.broadcast("NEW:x", txt) == {"personal": True, "channel": True}   # duplicate: nothing re-sent
    assert [m["chat_id"] for m in _H.sent] == ["42", "@yuktihub"]
    assert _H.sent[0]["text"] == _H.sent[1]["text"] and all(m["parse_mode"] == "HTML" for m in _H.sent)

def test_one_destination_failing_does_not_block_other_and_retries(tg_server, monkeypatch):
    _two_dest(monkeypatch, channel="@blocked")
    out = notify.broadcast("NEW:y", "hi")
    assert out == {"personal": True, "channel": False} and [m["chat_id"] for m in _H.sent] == ["42"]
    assert ("channel", "NEW:y") in notify._pending
    monkeypatch.setenv("TELEGRAM_CHANNEL_ID", "@yuktihub"); notify.retry_pending()   # channel fixed -> delivered once
    assert [m["chat_id"] for m in _H.sent] == ["42", "@yuktihub"] and not notify._pending
    notify.retry_pending(); assert len(_H.sent) == 2

def test_channel_only_and_personal_only(tg_server, monkeypatch):
    _two_dest(monkeypatch); monkeypatch.delenv("TELEGRAM_CHAT_ID")
    assert notify.configured() and list(notify.send_all("x")) == ["channel"]
    _two_dest(monkeypatch, channel=""); assert list(notify.send_all("x")) == ["personal"]

def test_html_is_escaped_and_token_not_leaked(tg_server, monkeypatch, caplog):
    _two_dest(monkeypatch); monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "BAD")
    rec = dict(_rec(), reasons=["<script>x</script> & y"])
    t = notify.fmt_signal_html("NEW", rec, "BTCUSDT")
    assert "<script>" not in t and "&lt;script&gt;" in t and "\n" in t and "\\n" not in t
    with caplog.at_level("INFO"): notify.broadcast("NEW:z", t)
    assert "BAD" not in caplog.text and "BAD" not in json.dumps(notify.status())
    assert "personal=FAILED" in caplog.text and "channel=FAILED" in caplog.text

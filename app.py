import os, re, time, threading, logging, secrets
from datetime import datetime, timezone
from flask import Flask, jsonify, render_template, request, session, redirect
import requests
from dotenv import load_dotenv

load_dotenv()
app = Flask(__name__)
PLACEHOLDERS = {"", "CHANGE_THIS_LONG_RANDOM_SECRET", "CHANGE_TO_A_LONG_RANDOM_SECRET", "CHANGE_TO_YOUR_6_DIGIT_PIN"}
SECRET = os.getenv("FLASK_SECRET", "").strip()
PIN = os.getenv("DASHBOARD_PIN", "").strip()

def config_errors():
    errs = []
    if SECRET in PLACEHOLDERS or len(SECRET) < 24:
        errs.append("FLASK_SECRET must be set to a random secret of at least 24 characters.")
    if not re.fullmatch(r"\d{6}", PIN):
        errs.append("DASHBOARD_PIN must be set to exactly 6 digits.")
    return errs

_errs = config_errors()
if _errs:
    msg = "Invalid configuration: " + " ".join(_errs)
    if os.getenv("ALLOW_INSECURE_DEV", "").lower() == "true":
        logging.warning("%s (continuing because ALLOW_INSECURE_DEV=true)", msg)
        SECRET = SECRET or secrets.token_hex(32)
    else:
        raise RuntimeError(msg)
app.secret_key = SECRET
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=os.getenv("SESSION_COOKIE_SECURE", "true").lower() == "true")
import json
from concurrent.futures import ThreadPoolExecutor
import market, notify
from analysis import analyze
from signals import evaluate, Tracker, CFG

SYMBOL = market.SYMBOL
TIMEFRAMES = market.TIMEFRAMES
try:
    REFRESH_SECONDS = max(5, int(os.getenv("REFRESH_SECONDS", "10")))
except ValueError:
    REFRESH_SECONDS = 10
ALERT_ON_FALLBACK = os.getenv("ALERT_ON_FALLBACK", "false").lower() == "true"
WS_BASE = os.getenv("BINANCE_WS_BASE", "wss://fstream.binance.com").rstrip("/")
log = logging.getLogger(__name__)


class Engine:
    """Holds per-timeframe candle data, analyses and signals. Each timeframe is fetched and analysed on its own."""

    def __init__(self):
        self.lock = threading.RLock()
        self.raw, self.source, self.analyses, self.errors = {}, {}, {}, {}
        self.fetched_at, self._analysed_key = {}, {}
        self.signals = {}
        self.refreshed = 0
        self.tracker = Tracker(os.getenv("STATE_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "state.json")))
        self._cc = {}

    def _load_tf(self, tf):
        rows, src = market.fetch_klines(tf, 500)
        return tf, rows, src

    def refresh(self):
        results = {}
        with ThreadPoolExecutor(max_workers=len(TIMEFRAMES)) as ex:
            futs = {tf: ex.submit(self._load_tf, tf) for tf in TIMEFRAMES}
            for tf, f in futs.items():
                try:
                    results[tf] = f.result()
                except Exception as e:  # noqa: BLE001
                    self.errors[tf] = str(e)
        events = []
        with self.lock:
            for tf, (_, rows, src) in results.items():
                self.raw[tf], self.source[tf], self.fetched_at[tf] = rows, src, time.time()
                self.errors.pop(tf, None)
                closed = [r for r in rows if r["closed"]]
                key = closed[-1]["time"] if closed else None
                if self._analysed_key.get(tf) != key or tf not in self.analyses:
                    try:
                        self.analyses[tf] = analyze(rows, tf)
                        self._analysed_key[tf] = key
                    except Exception as e:  # noqa: BLE001
                        self.analyses.pop(tf, None)
                        self.errors[tf] = str(e)
            live = self.raw["1m"][-1]["close"] if self.raw.get("1m") else None
            self.signals = {tf: evaluate(tf, self.analyses[tf], self.analyses, live) for tf in TIMEFRAMES if tf in self.analyses}
            if self.raw.get("1m"):
                events = self.tracker.process(self.signals, self.raw["1m"])
            self.refreshed = time.time()
        notify.retry_pending()
        self._send_events(events)

    def _send_events(self, events):
        if not events:
            return
        if any(s != "futures" for s in self.source.values()) and not ALERT_ON_FALLBACK:
            log.warning("Skipping %d alert(s): data is from the spot fallback, not Binance Futures.", len(events))
            return
        if not notify.configured():
            return
        for kind, rec in events:
            notify.broadcast(f'{kind}:{rec["id"]}', notify.fmt_signal_html(kind, rec, SYMBOL))
    def snapshot(self):
        if time.time() - self.refreshed > 3 * REFRESH_SECONDS:
            self.refresh()
        with self.lock:
            if not self.analyses:
                raise RuntimeError("; ".join(self.errors.values()) or "No data yet.")
            tfs = {tf: a for tf, a in self.analyses.items()}
            srcs = set(self.source.values())
            return {"ok": True, "symbol": SYMBOL, "server_time": time.time(), "refreshed_at": self.refreshed,
                    "source": "futures" if srcs == {"futures"} else "spot-fallback",
                    "timeframes": tfs, "signals": self.signals, "signal": self.signals.get("5m"),
                    "tracker": {"active": self.tracker.active(), "recent": self.tracker.records[-12:][::-1]},
                    "errors": dict(self.errors), "telegram": notify.status()}

    def candles(self, tf, limit):
        key = (tf, limit)
        c = self._cc.get(key)
        if c and time.time() - c[0] < 2:
            return c[1], c[2]
        rows, src = market.fetch_klines(tf, limit)
        self._cc[key] = (time.time(), rows, src)
        return rows, src

    def loop(self):
        while True:
            try:
                self.refresh()
            except Exception as e:  # noqa: BLE001
                log.warning("Engine refresh failed: %s", type(e).__name__)
            time.sleep(REFRESH_SECONDS)


engine = Engine()

@app.route("/login",methods=["GET","POST"])
def login():
    if request.method=="POST":
        if secrets.compare_digest(request.form.get("pin","").encode(), PIN.encode()):
            session["ok"]=True; return redirect("/")
        return render_template("login.html",error="Incorrect PIN.")
    return render_template("login.html",error=None)

@app.route("/logout")
def logout(): session.clear(); return redirect("/login")

@app.before_request
def protect():
    if request.endpoint not in ("login","static","healthz") and not session.get("ok"): return redirect("/login")

@app.route("/")
def index():
    streams = "/".join(f"{SYMBOL.lower()}@kline_{tf}" for tf in TIMEFRAMES)
    return render_template("index.html", symbol=SYMBOL, cfg={"ws": f"{WS_BASE}/stream?streams={streams}", "tfs": list(TIMEFRAMES),
                           "refresh": REFRESH_SECONDS})

@app.route("/api/analyze")
def api_analyze():
    try: return jsonify(engine.snapshot())
    except Exception as e: log.warning("Analysis failed: %s", e); return jsonify({"ok":False,"error":str(e)}),502

@app.route("/api/candles")
def api_candles():
    tf = request.args.get("tf", "5m")
    if tf not in TIMEFRAMES: return jsonify({"ok": False, "error": "Unsupported timeframe"}), 400
    try: limit = min(1000, max(2, int(request.args.get("limit", "500"))))
    except ValueError: limit = 500
    try:
        rows, src = engine.candles(tf, limit)
        return jsonify({"ok": True, "tf": tf, "source": src, "server_time": time.time(),
                        "candles": [{k: r[k] for k in ("time","open","high","low","close","closed")} for r in rows]})
    except Exception as e: log.warning("Candles failed: %s", e); return jsonify({"ok": False, "error": str(e)}), 502

@app.route("/api/test-telegram", methods=["POST"])
def test_telegram():
    if not notify.configured():
        return jsonify({"ok": False, "message": "Telegram not configured: set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID and/or TELEGRAM_CHANNEL_ID."}), 400
    res = notify.send_all(f"<b>{SYMBOL} SMC + ICT Analyzer</b>\nTelegram test notification. Alerts for new signals, TP and SL are enabled.")
    for n, (ok, msg) in res.items():
        log.info("Telegram test %s=%s", n, "ok" if ok else "FAILED")
    allok = all(ok for ok, _ in res.values())
    return jsonify({"ok": allok, "message": "; ".join(f"{n}: {m}" for n, (_, m) in res.items()),
                    "results": {n: {"ok": ok, "message": m} for n, (ok, m) in res.items()}}), (200 if allok else 502)

@app.route("/api/telegram-status")
def telegram_status(): return jsonify(notify.status())

@app.route("/healthz")
def healthz(): return jsonify({"ok": True})

if os.getenv("ENABLE_ENGINE", "true").lower() == "true":
    threading.Thread(target=engine.loop, daemon=True, name="engine").start()

if __name__=="__main__": app.run(host="0.0.0.0",port=int(os.getenv("PORT","8080")))

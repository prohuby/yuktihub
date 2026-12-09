import os, time, threading, logging
from datetime import datetime, timezone
from flask import Flask, jsonify, render_template, request, session, redirect
import requests
from dotenv import load_dotenv

load_dotenv()
app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET", "CHANGE_THIS_LONG_RANDOM_SECRET")
PIN = os.getenv("DASHBOARD_PIN", "")
SYMBOL = os.getenv("BINANCE_SYMBOL", "BTCUSDT").upper()
BASE = "https://fapi.binance.com"
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.getenv("TELEGRAM_CHAT_ID", "")
ALERT_INTERVAL = max(30, int(os.getenv("ALERT_INTERVAL_SECONDS", "60")))
_last_alert_key = None
log = logging.getLogger(__name__)

def fetch_klines(interval, limit=500):
    r = requests.get(BASE + "/fapi/v1/klines", params={"symbol": SYMBOL, "interval": interval, "limit": limit}, timeout=15)
    r.raise_for_status()
    raw = r.json()
    if not isinstance(raw, list) or not raw:
        raise RuntimeError("Binance returned no candle data.")
    return [{"time": int(x[0]//1000), "open":float(x[1]), "high":float(x[2]), "low":float(x[3]),
             "close":float(x[4]), "volume":float(x[5]), "closed": int(x[6]) < int(time.time()*1000)}
            for x in raw]

def confirmed(rows):
    # Ignore the currently forming candle for all signal calculations.
    out = rows[:-1] if rows and not rows[-1]["closed"] else rows[:]
    return out

def pivots(rows, left=3, right=3):
    highs, lows = [], []
    for i in range(left, len(rows)-right):
        if all(rows[i]["high"] > rows[j]["high"] for j in range(i-left,i)) and all(rows[i]["high"] >= rows[j]["high"] for j in range(i+1,i+right+1)):
            highs.append((i, rows[i]["high"]))
        if all(rows[i]["low"] < rows[j]["low"] for j in range(i-left,i)) and all(rows[i]["low"] <= rows[j]["low"] for j in range(i+1,i+right+1)):
            lows.append((i, rows[i]["low"]))
    return highs,lows

def analyze(rows):
    rows = confirmed(rows)
    if len(rows) < 80: raise RuntimeError("Not enough confirmed candle history.")
    highs,lows = pivots(rows)
    if len(highs)<2 or len(lows)<2: raise RuntimeError("Not enough confirmed swing points.")
    last=rows[-1]; close=last["close"]
    sh=highs[-1][1]; sl=lows[-1][1]
    prev_sh=highs[-2][1]; prev_sl=lows[-2][1]
    # Break of structure and change of character based on latest confirmed close vs last pivot.
    recent = rows[-12:]
    bull_break = close > sh and rows[-2]["close"] <= sh
    bear_break = close < sl and rows[-2]["close"] >= sl
    prior_bull = rows[-8]["close"] > prev_sh
    prior_bear = rows[-8]["close"] < prev_sl
    bos = "Bullish BOS" if bull_break else "Bearish BOS" if bear_break else "No fresh BOS"
    choch = "Bullish CHoCH" if bull_break and prior_bear else "Bearish CHoCH" if bear_break and prior_bull else "No fresh CHoCH"
    bias = "BULLISH" if close > sh else "BEARISH" if close < sl else ("BULLISH" if rows[-1]["close"]>rows[-20]["close"] else "BEARISH" if rows[-1]["close"]<rows[-20]["close"] else "NEUTRAL")
    # Equal-high/low liquidity pools (within 0.12%) and recent swing extremes.
    recent_highs=[p[1] for p in highs[-8:]]
    recent_lows=[p[1] for p in lows[-8:]]
    bsl=max(recent_highs); ssl=min(recent_lows)
    prior_window=rows[-21:-1]
    swept_bsl=last["high"] > max(x["high"] for x in prior_window) and close < max(x["high"] for x in prior_window)
    swept_ssl=last["low"] < min(x["low"] for x in prior_window) and close > min(x["low"] for x in prior_window)
    sweep="BSL sweep" if swept_bsl else "SSL sweep" if swept_ssl else "None"
    # FVGs: three-candle imbalance, only last 100 bars.
    fvgs=[]
    for i in range(max(2,len(rows)-100),len(rows)):
        a,c=rows[i-2],rows[i]
        if c["low"]>a["high"]:
            fvgs.append({"type":"Bullish FVG","low":round(a["high"],2),"high":round(c["low"],2),"time":c["time"]})
        if c["high"]<a["low"]:
            fvgs.append({"type":"Bearish FVG","low":round(c["high"],2),"high":round(a["low"],2),"time":c["time"]})
    # Order block estimate: last opposite candle preceding a displacement candle.
    ob=None
    for i in range(len(rows)-2,max(2,len(rows)-20),-1):
        x=rows[i]; nxt=rows[i+1]
        body=abs(nxt["close"]-nxt["open"])
        avg=sum(abs(z["close"]-z["open"]) for z in rows[max(0,i-12):i+1])/max(1,len(rows[max(0,i-12):i+1]))
        if body < avg*1.5: continue
        if nxt["close"]>nxt["open"] and x["close"]<x["open"]:
            ob={"type":"Bullish OB","low":round(x["low"],2),"high":round(x["high"],2),"time":x["time"]}; break
        if nxt["close"]<nxt["open"] and x["close"]>x["open"]:
            ob={"type":"Bearish OB","low":round(x["low"],2),"high":round(x["high"],2),"time":x["time"]}; break
    midpoint=(sh+sl)/2
    dealing="DISCOUNT" if close<midpoint else "PREMIUM"
    # OTE retracement band of latest swing range.
    rng=abs(sh-sl)
    ote={"bullish_low":round(sh-rng*.79,2),"bullish_high":round(sh-rng*.62,2),
         "bearish_low":round(sl+rng*.62,2),"bearish_high":round(sl+rng*.79,2)}
    return {"price":round(close,2),"bias":bias,"bos":bos,"choch":choch,"swing_high":round(sh,2),
            "swing_low":round(sl,2),"bsl":round(bsl,2),"ssl":round(ssl,2),"sweep":sweep,
            "fvgs":fvgs[-6:],"order_block":ob,"midpoint":round(midpoint,2),"dealing":dealing,
            "ote":ote,"candles":rows[-250:],"updated_at":datetime.now(timezone.utc).isoformat()}

def make_signal(a1h,a15,a5):
    # Require 1H directional context, 15M structure confirmation and 5M sweep + displacement/structure.
    long_ok=(a1h["bias"]=="BULLISH" and a15["bias"]=="BULLISH" and
             (a15["bos"]=="Bullish BOS" or a15["choch"]=="Bullish CHoCH") and
             a5["sweep"]=="SSL sweep" and a5["bias"]=="BULLISH" and a5["dealing"]=="DISCOUNT")
    short_ok=(a1h["bias"]=="BEARISH" and a15["bias"]=="BEARISH" and
              (a15["bos"]=="Bearish BOS" or a15["choch"]=="Bearish CHoCH") and
              a5["sweep"]=="BSL sweep" and a5["bias"]=="BEARISH" and a5["dealing"]=="PREMIUM")
    if long_ok:
        entry=a5["order_block"] or next((z for z in reversed(a5["fvgs"]) if z["type"]=="Bullish FVG"),None)
        entry_price=(entry["low"]+entry["high"])/2 if entry else a5["price"]
        stop=min(a5["swing_low"], a5["ssl"])*.999
        risk=max(entry_price-stop, entry_price*.001)
        return {"signal":"BUY","confidence":"SETUP CONFIRMED","direction":"LONG","entry_low":round(entry["low"],2) if entry else round(entry_price,2),
                "entry_high":round(entry["high"],2) if entry else round(entry_price,2),"entry":round(entry_price,2),
                "stop_loss":round(stop,2),"target_1":round(entry_price+risk*2,2),"target_2":round(entry_price+risk*3,2),
                "rr":"1:2 / 1:3","reason":"1H bullish bias + 15M bullish structure + 5M sell-side sweep and discount entry."}
    if short_ok:
        entry=a5["order_block"] or next((z for z in reversed(a5["fvgs"]) if z["type"]=="Bearish FVG"),None)
        entry_price=(entry["low"]+entry["high"])/2 if entry else a5["price"]
        stop=max(a5["swing_high"], a5["bsl"])*1.001
        risk=max(stop-entry_price, entry_price*.001)
        return {"signal":"SELL","confidence":"SETUP CONFIRMED","direction":"SHORT","entry_low":round(entry["low"],2) if entry else round(entry_price,2),
                "entry_high":round(entry["high"],2) if entry else round(entry_price,2),"entry":round(entry_price,2),
                "stop_loss":round(stop,2),"target_1":round(entry_price-risk*2,2),"target_2":round(entry_price-risk*3,2),
                "rr":"1:2 / 1:3","reason":"1H bearish bias + 15M bearish structure + 5M buy-side sweep and premium entry."}
    return {"signal":"WAIT","confidence":"NO VALID SETUP","direction":"—","reason":"Required 1H + 15M alignment, 5M liquidity sweep and premium/discount filters are not all present. Wait; do not force a trade."}

def snapshot():
    c5=fetch_klines("5m",500); c15=fetch_klines("15m",500); c1h=fetch_klines("1h",500)
    a5,a15,a1h=analyze(c5),analyze(c15),analyze(c1h)
    return {"ok":True,"symbol":SYMBOL,"timeframes":{"5m":a5,"15m":a15,"1h":a1h},"signal":make_signal(a1h,a15,a5)}

def telegram_send(message):
    if not TG_TOKEN or not TG_CHAT: return False,"Telegram credentials are not configured."
    r=requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",json={"chat_id":TG_CHAT,"text":message},timeout=15)
    r.raise_for_status()
    return True,"Telegram message sent."

def alert_loop():
    global _last_alert_key
    while True:
        try:
            d=snapshot(); s=d["signal"]
            key=f'{s["signal"]}|{d["timeframes"]["5m"]["updated_at"]}'
            if s["signal"] in ("BUY","SELL") and key!=_last_alert_key:
                telegram_send(f'BTC SMC ICT {s["signal"]} ALERT\\n{SYMBOL}\\nEntry: {s.get("entry_low")} - {s.get("entry_high")}\\nSL: {s.get("stop_loss")}\\nTP1: {s.get("target_1")}\\nTP2: {s.get("target_2")}\\n{s["reason"]}\\nEducational alert; verify before trading.')
                _last_alert_key=key
        except Exception as e: log.warning("Alert polling: %s",e)
        time.sleep(ALERT_INTERVAL)

@app.route("/login",methods=["GET","POST"])
def login():
    if request.method=="POST":
        if PIN and request.form.get("pin")==PIN:
            session["ok"]=True; return redirect("/")
        return render_template("login.html",error="Incorrect PIN or PIN not configured.")
    return render_template("login.html",error=None)

@app.route("/logout")
def logout(): session.clear(); return redirect("/login")

@app.before_request
def protect():
    if request.endpoint not in ("login","static") and not session.get("ok"): return redirect("/login")

@app.route("/")
def index(): return render_template("index.html",symbol=SYMBOL)

@app.route("/api/analyze")
def api_analyze():
    try: return jsonify(snapshot())
    except Exception as e: log.exception("Analysis failed"); return jsonify({"ok":False,"error":str(e)}),502

@app.route("/api/test-telegram",methods=["POST"])
def test_telegram():
    try:
        ok,msg=telegram_send("BTC SMC ICT Analyzer: Telegram test successful.")
        return jsonify({"ok":ok,"message":msg}),(200 if ok else 400)
    except Exception as e: return jsonify({"ok":False,"message":str(e)}),502

if TG_TOKEN and TG_CHAT and os.getenv("ENABLE_TELEGRAM_POLLER","true").lower()=="true":
    threading.Thread(target=alert_loop,daemon=True,name="telegram-alert-poller").start()

if __name__=="__main__": app.run(host="0.0.0.0",port=int(os.getenv("PORT","8080")))

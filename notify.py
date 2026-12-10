"""Telegram delivery. Credentials come only from environment variables and never appear in logs or responses."""
import os, time, logging, threading
import requests

log = logging.getLogger(__name__)
API = os.getenv("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")
state = {"last_ok": None, "last_error": None, "last_attempt": None}
_lock = threading.Lock()


def creds():
    return os.getenv("TELEGRAM_BOT_TOKEN", "").strip(), os.getenv("TELEGRAM_CHAT_ID", "").strip()


def configured():
    t, c = creds()
    return bool(t and c)


def status():
    t, c = creds()
    return {"configured": bool(t and c), "token_set": bool(t), "chat_id_set": bool(c), **state}


def send(text):
    """Returns (ok, human message). Never raises; never includes the token."""
    token, chat = creds()
    if not token or not chat:
        missing = [n for n, v in (("TELEGRAM_BOT_TOKEN", token), ("TELEGRAM_CHAT_ID", chat)) if not v]
        return False, "Telegram not configured: set " + " and ".join(missing) + " in Railway variables."
    with _lock:
        state["last_attempt"] = time.time()
    try:
        r = requests.post(f"{API}/bot{token}/sendMessage", json={"chat_id": chat, "text": text[:4000],
                          "disable_web_page_preview": True}, timeout=15)
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code == 200 and body.get("ok"):
            state["last_ok"], state["last_error"] = time.time(), None
            return True, "Telegram message sent."
        desc = str(body.get("description") or f"HTTP {r.status_code}")[:200].replace(token, "***")
        hint = {401: " (bot token is invalid)", 400: " (check TELEGRAM_CHAT_ID; send /start to the bot first)",
                403: " (the bot cannot message this chat; press Start in the bot chat)", 404: " (bot token is invalid)"}.get(r.status_code, "")
        state["last_error"] = f"Telegram rejected the message: {desc}{hint}"
        return False, state["last_error"]
    except requests.RequestException as e:   # exception text can contain the URL (and token): log only the class
        state["last_error"] = f"Could not reach Telegram ({type(e).__name__})."
        log.warning("Telegram send failed: %s", type(e).__name__)
        return False, state["last_error"]


def fmt_signal(kind, rec, symbol):
    tf = rec["tf"].upper()
    head = f'{symbol} {tf} {rec["signal"]}'
    if kind == "NEW":
        body = (f'NEW SIGNAL: {head}\nConfidence: {rec["confidence"]}/100\nEntry: {rec["entry"]} (zone {rec["entry_low"]}-{rec["entry_high"]})\n'
                f'Stop Loss: {rec["stop_loss"]}\nTP1: {rec["target_1"]}\nTP2: {rec["target_2"]}\nTP3: {rec["target_3"]}\n'
                f'Risk/Reward: {rec["rr_text"]}\nReasons:\n' + "\n".join("- " + x for x in rec["reasons"][:6]))
    elif kind == "SL":
        body = f'STOP LOSS HIT: {head}\nEntry {rec["entry"]}  SL {rec["stop_loss"]}' + (f'\nTargets reached before stop: TP{max(rec["hits"])}' if rec["hits"] else "")
    else:
        n = kind[-1]
        body = f'{kind} HIT: {head}\nEntry {rec["entry"]}  TP{n} {rec["target_" + n]}'
    return body + "\nEducational alert, not financial advice."

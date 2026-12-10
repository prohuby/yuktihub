"""Telegram delivery. Credentials come only from environment variables and never appear in logs or responses."""
import os, time, logging, threading, html as _html
import requests

log = logging.getLogger(__name__)
API = os.getenv("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")
state = {"last_ok": None, "last_error": None, "last_attempt": None}
_lock = threading.Lock()


def creds():
    return os.getenv("TELEGRAM_BOT_TOKEN", "").strip(), os.getenv("TELEGRAM_CHAT_ID", "").strip()


def channel_id():
    return os.getenv("TELEGRAM_CHANNEL_ID", "").strip()


def destinations():
    """[(name, chat_id)] for every destination that is configured. Personal chat first, then the public channel."""
    chat, chan = creds()[1], channel_id()
    return [(n, v) for n, v in (("personal", chat), ("channel", chan)) if v]


def configured():
    return bool(creds()[0] and destinations())


def status():
    t, c = creds()
    return {"configured": configured(), "token_set": bool(t), "chat_id_set": bool(c), "channel_id_set": bool(channel_id()),
            "destinations": {n: dict(d) for n, d in dest_state.items()}, "pending_retries": len(_pending), **state}


dest_state = {"personal": {"last_ok": None, "last_error": None}, "channel": {"last_ok": None, "last_error": None}}
_delivered, _pending = set(), {}   # _delivered: (destination, event key) already sent; _pending: failed, to retry
MAX_ATTEMPTS, PENDING_TTL = 5, 1800


def _post(name, chat, text, html=False):
    """Returns (ok, human message). Never raises; never includes the token."""
    token = creds()[0]
    if not token or not chat:
        missing = [n for n, v in (("TELEGRAM_BOT_TOKEN", token), ({"personal": "TELEGRAM_CHAT_ID", "channel": "TELEGRAM_CHANNEL_ID"}[name], chat)) if not v]
        return False, "Telegram not configured: set " + " and ".join(missing) + " in Railway variables."
    with _lock:
        state["last_attempt"] = time.time()
    payload = {"chat_id": chat, "text": text[:4000], "disable_web_page_preview": True}
    if html:
        payload["parse_mode"] = "HTML"
    try:
        r = requests.post(f"{API}/bot{token}/sendMessage", json=payload, timeout=15)
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code == 200 and body.get("ok"):
            state["last_ok"], state["last_error"] = time.time(), None
            dest_state[name].update(last_ok=time.time(), last_error=None)
            return True, "Telegram message sent."
        desc = str(body.get("description") or f"HTTP {r.status_code}")[:200].replace(token, "***")
        who = "TELEGRAM_CHAT_ID" if name == "personal" else "TELEGRAM_CHANNEL_ID"
        hint = {401: " (bot token is invalid)", 400: f" (check {who})",
                403: " (the bot cannot post here: personal chats need /start; channels need the bot as admin with Post Messages)",
                404: " (bot token is invalid)"}.get(r.status_code, "")
        state["last_error"] = dest_state[name]["last_error"] = f"Telegram rejected the message: {desc}{hint}"
        return False, state["last_error"]
    except requests.RequestException as e:   # exception text can contain the URL (and token): log only the class
        state["last_error"] = dest_state[name]["last_error"] = f"Could not reach Telegram ({type(e).__name__})."
        log.warning("Telegram send failed: %s", type(e).__name__)
        return False, state["last_error"]


def send(text):
    """Personal chat, plain text (original behaviour)."""
    return _post("personal", creds()[1], text)


def send_all(text, html=True):
    """Send to every configured destination independently. Returns {name: (ok, message)}."""
    return {n: _post(n, c, text, html) for n, c in destinations()}


def broadcast(key, text, html=True):
    """Deliver an event once per destination. A failure in one destination never blocks the other; failures are retried
    by retry_pending(). Logs one line per destination. Returns {name: ok}."""
    out = {}
    for name, chat in destinations():
        if (name, key) in _delivered:
            out[name] = True
            continue
        ok, msg = _post(name, chat, text, html)
        if ok:
            _delivered.add((name, key)); _pending.pop((name, key), None)
            log.info("Telegram delivery %s=ok event=%s", name, key)
        else:
            _pending.setdefault((name, key), {"text": text, "html": html, "attempts": 0, "since": time.time()})["attempts"] += 1
            log.warning("Telegram delivery %s=FAILED event=%s: %s", name, key, msg)
        out[name] = ok
    return out


def retry_pending():
    for (name, key), p in list(_pending.items()):
        if (name, key) in _delivered or p["attempts"] >= MAX_ATTEMPTS or time.time() - p["since"] > PENDING_TTL:
            if (name, key) not in _delivered:
                log.warning("Telegram delivery %s=GIVEN UP event=%s", name, key)
            _pending.pop((name, key), None)
            continue
        chat = dict(destinations()).get(name)
        if not chat:
            continue
        ok, msg = _post(name, chat, p["text"], p["html"])
        p["attempts"] += 1
        if ok:
            _delivered.add((name, key)); _pending.pop((name, key), None)
            log.info("Telegram delivery %s=ok (retry) event=%s", name, key)
        else:
            log.warning("Telegram delivery %s=FAILED (retry %d/%d) event=%s: %s", name, p["attempts"], MAX_ATTEMPTS, key, msg)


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


def fmt_signal_html(kind, rec, symbol):
    """Same content as fmt_signal, formatted with Telegram HTML. Every dynamic value is escaped."""
    e = lambda v: _html.escape(str(v))
    tf = e(rec["tf"].upper()); sym = e(symbol); sig = rec["signal"]
    icon = "\U0001F7E2" if sig == "BUY" else "\U0001F534"
    head = f'<b>{sym} {tf} {e(sig)}</b>'
    if kind == "NEW":
        body = (f'{icon} <b>NEW SIGNAL</b>\n{head}\nConfidence: <b>{e(rec["confidence"])}/100</b>\n\n'
                f'<b>Entry:</b> <code>{e(rec["entry"])}</code> (zone {e(rec["entry_low"])} - {e(rec["entry_high"])})\n'
                f'<b>Stop Loss:</b> <code>{e(rec["stop_loss"])}</code>\n'
                f'<b>TP1:</b> <code>{e(rec["target_1"])}</code>\n<b>TP2:</b> <code>{e(rec["target_2"])}</code>\n'
                f'<b>TP3:</b> <code>{e(rec["target_3"])}</code>\n<b>Risk/Reward:</b> {e(rec["rr_text"])}\n\n'
                '<b>Reasons</b>\n' + "\n".join("\u2022 " + e(x) for x in rec["reasons"][:6]))
    elif kind == "SL":
        body = (f'\u274C <b>STOP LOSS HIT</b>\n{head}\nEntry <code>{e(rec["entry"])}</code>  SL <code>{e(rec["stop_loss"])}</code>'
                + (f'\nTargets reached before stop: TP{max(rec["hits"])}' if rec["hits"] else ""))
    else:
        n = kind[-1]
        body = f'\u2705 <b>{e(kind)} HIT</b>\n{head}\nEntry <code>{e(rec["entry"])}</code>  TP{e(n)} <code>{e(rec["target_" + n])}</code>'
    return body + "\n\n<i>Educational alert, not financial advice.</i>"

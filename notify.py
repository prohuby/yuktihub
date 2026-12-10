"""Telegram delivery. Credentials come only from environment variables and never appear in logs or responses."""
import os, time, logging, threading
import requests

log = logging.getLogger(__name__)
API = os.getenv("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")
state = {"last_ok": None, "last_error": None, "last_attempt": None}
_lock = threading.Lock()


def creds():
    return os.getenv("TELEGRAM_BOT_TOKEN", "").strip(), os.getenv("TELEGRAM_CHAT_ID", "").strip()


def channel_id():
    """Public channel (e.g. @yuktihub). A bare name gets the @ prefix; numeric -100... ids are kept as is."""
    c = os.getenv("TELEGRAM_CHANNEL_ID", "").strip()
    if c and not c.startswith("@") and not c.lstrip("-").isdigit():
        c = "@" + c
    return c


def configured():
    t, c = creds()
    return bool(t and (c or channel_id()))


dest_state = {"personal": {"last_ok": None, "last_error": None}, "channel": {"last_ok": None, "last_error": None}}
_sent_keys = set()   # (destination, dedupe key) already delivered


def status():
    t, c = creds()
    return {"configured": configured(), "token_set": bool(t), "chat_id_set": bool(c), "channel_id_set": bool(channel_id()),
            **state, "destinations": dest_state}


def _explain(code, desc):
    d = desc.lower()
    if code in (401, 404):
        return "bot token is invalid or revoked"
    if "chat not found" in d:
        return "chat not found: wrong ID/username, or the bot is not a member/admin of that chat"
    if code == 403 and "kicked" in d:
        return "bot was removed from the chat; re-add it as admin"
    if code == 403 and ("not enough rights" in d or "administrator" in d):
        return "bot lacks Post Messages permission in the channel"
    if code == 403:
        return "forbidden: the bot cannot message this chat (press Start for personal chats; add as channel admin for channels)"
    if code == 400 and ("chat_id" in d or "peer_id" in d):
        return "invalid chat/channel ID"
    if code == 400:
        return "bad request (check the ID and message text)"
    if code == 429:
        return "rate limited by Telegram"
    return ""


def send_to(dest, chat, text):
    """Send to one destination ('personal' or 'channel'). Returns (ok, message). Never raises; never includes the token."""
    token = creds()[0]
    if not token or not chat:
        missing = "TELEGRAM_BOT_TOKEN" if not token else ("TELEGRAM_CHAT_ID" if dest == "personal" else "TELEGRAM_CHANNEL_ID")
        msg = f"Telegram not configured: set {missing} in Railway variables."
        dest_state[dest]["last_error"] = msg
        log.warning("Telegram delivery [%s] SKIPPED: %s", dest, msg)
        return False, msg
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
            mid = (body.get("result") or {}).get("message_id")
            now = time.time()
            state["last_ok"], state["last_error"] = now, None
            dest_state[dest].update(last_ok=now, last_error=None)
            log.info("Telegram delivery [%s] OK (HTTP 200, message_id=%s)", dest, mid)
            return True, f"Telegram {dest} message sent (message_id={mid})."
        desc = str(body.get("description") or f"HTTP {r.status_code}")[:200].replace(token, "***")
        why = _explain(r.status_code, desc)
        msg = f"Telegram rejected the {dest} message: HTTP {r.status_code} {desc}" + (f" ({why})" if why else "")
        state["last_error"] = dest_state[dest]["last_error"] = msg
        log.warning("Telegram delivery [%s] FAILED: %s", dest, msg)
        return False, msg
    except requests.RequestException as e:   # exception text can contain the URL (and token): log only the class
        msg = f"Could not reach Telegram ({type(e).__name__}) for {dest}."
        state["last_error"] = dest_state[dest]["last_error"] = msg
        log.warning("Telegram delivery [%s] FAILED: %s", dest, msg)
        return False, msg


def send(text):
    """Personal chat only (original behaviour). Returns (ok, message)."""
    return send_to("personal", creds()[1], text)


def send_all(text, key=None):
    """Independent delivery to personal chat and public channel; one failing never blocks the other.
    With `key`, a destination that already received that key is skipped (no duplicates). Returns {dest: (ok, msg)}."""
    out = {}
    for dest, chat in (("personal", creds()[1]), ("channel", channel_id())):
        if not chat:
            log.warning("Telegram delivery [%s] skipped: not configured", dest)
            out[dest] = (False, f"{dest} not configured")
            continue
        with _lock:
            dup = key is not None and (dest, key) in _sent_keys
        if dup:
            log.info("Telegram delivery [%s] duplicate suppressed: %s", dest, key)
            out[dest] = (True, "duplicate suppressed")
            continue
        ok, msg = send_to(dest, chat, text)
        if ok and key is not None:
            with _lock:
                _sent_keys.add((dest, key))
        out[dest] = (ok, msg)
    return out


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

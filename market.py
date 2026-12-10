"""Binance market data access with base-URL fallback. Each timeframe is fetched independently."""
import os, time, logging
import requests

log = logging.getLogger(__name__)
TIMEFRAMES = ("1m", "5m", "15m", "1h")
TF_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600}
SYMBOL = os.getenv("BINANCE_SYMBOL", "BTCUSDT").upper()
FUTURES_BASES = [b.strip().rstrip("/") for b in os.getenv("BINANCE_BASE", "https://fapi.binance.com").split(",") if b.strip()]
# Spot mirror is only used when every futures host refuses the server (e.g. HTTP 451 geo-block). Always labelled.
SPOT_FALLBACK = os.getenv("ALLOW_SPOT_FALLBACK", "true").lower() == "true"
SPOT_BASE = os.getenv("BINANCE_SPOT_FALLBACK_BASE", "https://data-api.binance.vision").rstrip("/")
_http = requests.Session()
_bad_until = {}   # base -> unix time until which it is skipped


def _parse(raw):
    now_ms = int(time.time() * 1000)
    return [{"time": int(x[0] // 1000), "open": float(x[1]), "high": float(x[2]), "low": float(x[3]),
             "close": float(x[4]), "volume": float(x[5]), "closed": int(x[6]) < now_ms} for x in raw]


def fetch_klines(tf, limit=500):
    """Return (rows, source). source is 'futures' or 'spot-fallback'. Raises RuntimeError if all fail."""
    if tf not in TF_SECONDS:
        raise ValueError("Unsupported timeframe: " + tf)
    errors = []
    attempts = [(b + "/fapi/v1/klines", "futures", b) for b in FUTURES_BASES]
    if SPOT_FALLBACK:
        attempts.append((SPOT_BASE + "/api/v3/klines", "spot-fallback", SPOT_BASE))
    now = time.time()
    attempts.sort(key=lambda a: _bad_until.get(a[2], 0) > now)  # healthy hosts first, stable otherwise
    for url, source, base in attempts:
        try:
            r = _http.get(url, params={"symbol": SYMBOL, "interval": tf, "limit": limit}, timeout=10)
            r.raise_for_status()
            raw = r.json()
            if not isinstance(raw, list) or not raw:
                raise RuntimeError("empty response")
            _bad_until.pop(base, None)
            return _parse(raw), source
        except Exception as e:  # noqa: BLE001
            _bad_until[base] = time.time() + 30
            code = getattr(getattr(e, "response", None), "status_code", None)
            errors.append(f"{source}: {'HTTP %s' % code if code else type(e).__name__}")
    raise RuntimeError("Binance unreachable (" + "; ".join(errors) + ")")

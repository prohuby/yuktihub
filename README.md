# BTC SMC + ICT Analyzer (Binance)

Read-only BTCUSDT market analysis using Binance USD-M Futures public klines (no API key, no order placement).

## Included
- Binance BTCUSDT candles on 5m, 15m and 1h
- Calculations exclude the currently-forming candle
- Rule-based BOS, CHoCH, FVG, order-block estimate, BSL/SSL sweeps, premium/discount and OTE bands
- BUY / SELL / WAIT setup panel with estimated entry zone, stop loss and 2R/3R targets
- Candlestick chart with BUY/SELL markers
- Six-digit PIN gate and optional Telegram alerts

## Railway variables
`DASHBOARD_PIN` (exactly six digits) and `FLASK_SECRET` (random, 24+ characters) are required: the app refuses to start without them. Set `ALLOW_INSECURE_DEV=true` and `SESSION_COOKIE_SECURE=false` only for local development. For Telegram, set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`. Never commit `.env` or expose Telegram token.

## Deploy
Upload all files to a GitHub repository, connect it to Railway, and deploy. Railway detects `requirements.txt` and `railway.json`.

## Important
The BUY/SELL labels mean the programmed checklist aligned on the last closed candles; they do not guarantee profitable trades. SMC/ICT concepts are subjective and these are transparent approximations. Entry, SL and targets are model estimates; check the chart and risk independently. This version uses Binance USD-M perpetual public klines for BTCUSDT (the TradingView-style perpetual market symbol is commonly shown as BTCUSDT.P). No trading or order execution is implemented. Test in paper trading before using live capital.

## v2 changes
- Timeframes 1m, 5m, 15m, 1h; each has its own candles, analysis and signal rules (the 1M scalp signal needs no other timeframe).
- Live chart: browser WebSocket to Binance Futures kline streams with automatic reconnect (exponential backoff, stale-socket watchdog) and a REST fallback via `/api/candles`. Header shows LIVE / REST fallback / Reconnecting / OFFLINE and last update time.
- Signals: BUY/SELL/WAIT with confidence 0-100, Entry/SL/TP1-3, R:R and the exact checks passed or failed. Issued signals are tracked against 1m candles; Telegram alerts go out for new signal, TP1/TP2/TP3 and SL (once each). If SL and a TP are in the same candle, SL is counted.
- Telegram: `/api/test-telegram` and the Test button report Telegram's real error; token never appears in logs or responses. Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in Railway variables.
- Tests: `pip install pytest && pytest tests`.

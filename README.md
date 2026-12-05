# Damru V2 — Read-only NSE Trading Workstation

Damru is an AI-assisted NSE market scanner and paper-trading workstation. It uses Zerodha Kite Connect for market data, quotes, candles and intraday position monitoring. **The application is intentionally read-only with respect to broker orders.** It does not place, modify or cancel Zerodha orders, and it does not call `kite.holdings()`.

## Features

- NSE stock and supported index monitoring (NIFTY 50, BANK NIFTY, FINNIFTY and SENSEX where Kite provides quotes).
- Scalping, intraday, swing and positional scan profiles with multiple candle timeframes.
- Quantitative candidate normalization, risk checks and optional encrypted AI analysis.
- Dashboard, AI assistant, signal journal and Telegram notifications.
- Paper-trade ledger with simulated entries, exits, brokerage and slippage.
- Kite portfolio/position view is informational and read-only.
- Browser notifications are opt-in, request permission only after the user clicks Enable, and require browser permission. They are generated from dashboard polling; this build does not include a remote Web Push subscription service.

## Run locally

1. Install Python 3.11.
2. Create and activate a virtual environment.
3. Install dependencies: `pip install -r requirements.txt`.
4. Copy `.env.example` to `.env` and add only the credentials for services you intend to use.
5. Start the server: `python main.py`.
6. Open `http://localhost:10000/dashboard`.

The server binds to `0.0.0.0` and uses the `PORT` environment variable supplied by Render (10000 is the local default).

## Render deployment

- Create a Python Web Service from this repository.
- Build command: `pip install -r requirements.txt`
- Start command: `python main.py`
- Keep the root directory blank when the project files are in the repository root.
- Add the optional environment variables from `.env.example` in Render. Never commit `.env` or credentials.
- Render's free filesystem is ephemeral. Scanner state can be persisted with GitHub Gist; the local paper-trade ledger can reset on instance replacement/restart unless a persistent disk or external persistence is configured.

## Important safety boundary

Damru is a research and paper-trading tool, not a broker execution terminal. There are no live order routes in this build. Do not add broker order placement, modification or cancellation calls to this project. Validate signals independently before making any real-world investment decision.

## Tests

Run: `python -m unittest discover -s tests -v`

## Dashboard repair note
The supplied dashboard and AI page in the v2 archive contained malformed JavaScript template syntax, which prevented the browser from rendering them. This repaired package restores the last syntax-valid dashboard and AI chat pages from the preceding Damru index-fix package while retaining the v2 Python backend and project files.

This build is strictly read-only for broker execution: the `/api/place-order` route and live-order modal were removed. Use the Paper Trading workspace for simulated trades. The UI scripts pass Node syntax checks, all Python files compile, the app imports and creates its routes, and the included test suite passes.

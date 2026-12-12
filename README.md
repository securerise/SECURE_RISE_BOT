# SECURE-RISE Trading Bot Worker

Python background worker that powers the SECURE-RISE demo trading system:

- Connects to the **Deriv public WebSocket API** (no real orders, no authorize).
- Discovers eligible synthetic volatility instruments dynamically
  (all 1-second indices are excluded).
- Collects live ticks → `market_ticks` → publishes a **delayed feed**
  (`DELAY_SECONDS`, default 55s) → `delayed_market_ticks`.
- Builds OHLC candles (1m / 5m / 15m) from delayed ticks → `market_candles`.
- Runs the versioned strategy **`SR_DEMO_STRATEGY_V1`** on the delayed feed only.
- Simulates Rise/Fall contracts on **demo balances only**, with an auditable
  `bot_ledger` and atomic balance updates.

The Next.js app reads the same `secure-rise` MongoDB database through
authenticated API routes. The browser never touches MongoDB or this worker.

## Requirements

- Python 3.11+
- MongoDB (same cluster as the Next.js app — database `secure-rise`)
- A Deriv **App ID** (free): https://api.deriv.com → Dashboard → Register app

## Setup (local)

```bash
cd SR_TRADING_BOT
python -m venv venv
# Windows: venv\Scripts\activate   |   Linux/macOS: source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # then fill in MONGODB_URI and DERIV_APP_ID
python main.py
```

The worker validates `MONGODB_URI` and `DERIV_APP_ID` at startup and exits
with a clear error if either is missing.

## Tests

```bash
python -m pytest tests -q
```

Tests use a mocked Deriv WebSocket — no real connections or trades.

## Environment variables

See `.env.example`. Key ones:

| Variable | Purpose |
|---|---|
| `MONGODB_URI` | MongoDB connection string (server-side only) |
| `MONGODB_DB` | Database name (default `secure-rise`) |
| `DERIV_APP_ID` | Deriv app id for the public WS endpoint |
| `DELAY_SECONDS` | Delayed feed lag, 50–60 recommended (default 55) |
| `BOT_ENV` | Environment label (default `demo`) |
| `CONTRACT_DURATION_SEC` | Simulated contract duration (default 60) |
| `VIRTUAL_PAYOUT_RATE` | Virtual payout model rate (default 0.95 → 1.95x) |
| `DEFAULT_STAKE` | Fallback stake when config doesn't set one |
| `MAX_OPEN_CONTRACTS` | Concurrent contract cap per user |
| `STRATEGY_VERSION` | `SR_DEMO_STRATEGY_V1` |
| `STRATEGY_LOOKBACK_TICKS` | Ticks compared by the strategy (default 3) |
| `LEADER_LOCK_TTL_SEC` | Single-instance lease TTL (default 30) |

> **Payout model:** contract payouts use a clearly-labelled *virtual* model
> (`payout = stake × (1 + VIRTUAL_PAYOUT_RATE)`), recorded as
> `quoteSource: "virtual_model"` on every transaction. It is **not** a Deriv
> proposal quote. Deriv's `proposal` API requires an authorized session and is
> intentionally not used — no real-money operations exist in this worker.

## MongoDB collections created

`market_instruments`, `market_ticks`, `delayed_market_ticks`,
`market_candles`, `market_status`, `worker_leases`, `bot_configs`,
`bot_transactions`, `bot_ledger`, `bot_activity_logs` — all indexes are
created automatically at startup (`ensure_indexes`).

## VPS deployment (Linux)

```bash
# 1. Copy the project
sudo mkdir -p /opt/secure-rise-bot
sudo cp -r SR_TRADING_BOT/* /opt/secure-rise-bot/
cd /opt/secure-rise-bot

# 2. Python env
sudo useradd -r -s /usr/sbin/nologin srbot || true
sudo python3 -m venv venv
sudo ./venv/bin/pip install -r requirements.txt
sudo chown -R srbot:srbot /opt/secure-rise-bot

# 3. Secrets
sudo -u srbot cp .env.example .env
sudo -u srbot nano .env   # set MONGODB_URI + DERIV_APP_ID

# 4. MongoDB Atlas: Network Access → add your VPS public IP.
#    Create a dedicated DB user with readWrite on secure-rise only.

# 5. systemd
sudo cp deployment/secure-rise-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now secure-rise-bot
```

### Commands

```bash
sudo systemctl start secure-rise-bot
sudo systemctl stop secure-rise-bot
sudo systemctl restart secure-rise-bot
sudo journalctl -u secure-rise-bot -f        # logs
curl http://localhost:3000/api/market/instruments   # sanity check data flows
```

`Restart=always` is configured — the worker auto-restarts on crashes.

### Single instance

Only one worker may run: a MongoDB lease (`worker_leases.bot_engine`) with a
TTL ensures a second instance stays in standby. Safe to run on multiple VPS
nodes; only the lease holder trades.

## Recovery & safety

- Deriv WS reconnects with exponential backoff (1s → 60s cap).
- Pending delayed ticks survive restarts (published when due).
- Contracts are idempotent (`idempotencyKey` unique index) — no double
  trades or double settlements after restart.
- Ledger + balance updates run in a MongoDB transaction when supported,
  with an ordered fallback.
- Demo engine re-verifies `demoBotActivated` and `accountMode=="demo"` from
  MongoDB every cycle — the frontend cannot bypass this.
- `users.liveTradingBalance` is never touched by this worker.

## Architecture map

```
Deriv WS ──► market_collector ──► market_ticks ──► delay_engine
                                                   │  (DELAY_SECONDS)
                                                   ▼
                                          delayed_market_ticks ──► candle_engine ──► market_candles
                                                   │
                                          bot_engine (SR_DEMO_STRATEGY_V1)
                                                   │
                        bot_configs ── eligibility check (users.demoBotActivated)
                                                   ▼
                              bot_transactions + bot_ledger + users.demoTradingBalance
                                                   │
                        Next.js API routes (auth) ◄┘  ──► Terminal / Bot pages
```

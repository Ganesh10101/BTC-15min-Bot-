# KXBTC15M — One Win, One Evening

Python 3.10+ implementation of the final Canva strategy. **Default mode is Kalshi's demo exchange (mock funds).** Live order placement is explicitly opt-in. Local tests exercise a fake exchange; neither demo nor production order placement has been tested here.

## Strategy

- Restrict discovery to `KXBTC15M`, not other BTC series.
- Every day, including weekends, use Eastern Time (`America/New_York`). The first contract interval opens at 17:00 and closes at 17:15. The last opens at 21:45 and closes at 22:00. These are 20 scheduled slots, not 21.
- Submit one post-only resting limit order for 100 YES contracts at $0.01, and one for 100 NO contracts at $0.01. Two orders of 100 contracts, not 200 separate orders. In Kalshi's V2 YES-book representation the NO purchase is an ask at $0.99. The requests are sequential; they are not atomic. If the first request reports a fill before the second request, the opposite order is not sent.
- On the first detected partial or full fill, cancel the opposite bid. Allow the remaining original-side order to fill until the market closes. Both orders expire on the exchange at market close. Polling and cancellation are not instantaneous. If both sides receive fills, cancel any remainder and halt the session as a safety override.
- Hold purchased contracts to official binary settlement. A positive quantity on the winning outcome locks that evening, even if fewer than 100 contracts filled. A losing settlement or no fill does not lock the evening.
- The bot does not place new orders while a previous market is unresolved. It skips a slot when its first 60 seconds have passed, rather than entering late; a delayed settlement can therefore reduce the number of attempts. The daily lock is persisted across restart. On the next Eastern calendar day a new session is eligible only at 17:00.
- Uses a conservative daily **order reservation** cap: $40 = 20 slots × 2 sides × 100 contracts × $0.01. This is NOT a guaranteed maximum total loss (fees and other account positions are excluded). One fully filled side costs $1; both cost $2. The pitch's single-side model gives a $20 maximum stake per full session. Actual fills and fees may differ. The program reports settlement P&L using the limit price and actual reported fees, not an assumed zero fee. No leverage, doubling, automatic transfers or sell-to-exit.
- Explicitly halts the session on uncertainty, API failure, ambiguous submission, nonbinary settlement, or dual fills. No automatic re-submission of an ambiguous POST. The program keeps reconciling and will not open any further positions until pending intents are resolved. In case of an ambiguous submission absent from the API, it may block indefinitely; see recovery below.

## Setup

1. Extract these files into a dedicated directory, or add them to the root of your existing BTC-15min-Bot- repository. Do not replace `data_collector.py` or `analyze.py`.
2. Install Python 3.10+ and create a virtual environment:

```bash
python -m venv .venv
source .venv/bin/activate       # macOS / Linux
# Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m unittest -v test_bot
```

3. Register a demo account at https://demo.kalshi.co/ and generate an API key. Demo and live credentials are separate. Both Ed25519 and RSA private keys are supported. Keep your key file local, outside your Git repository. Do not paste a private key into a chat or commit it to Git.

macOS/Linux:

```bash
export KALSHI_KEY_ID='your-demo-key-id'
export KALSHI_PRIVATE_KEY_PATH='/absolute/path/to/your-demo-key.pem'
python bot.py --mode demo
```

Windows PowerShell:

```powershell
$env:KALSHI_KEY_ID = 'your-demo-key-id'
$env:KALSHI_PRIVATE_KEY_PATH = 'C:\path\to\your-demo-key.pem'
python bot.py --mode demo
```

If no eligible KXBTC15M market exists in demo, the process remains idle. The demo environment's product availability and price behavior can differ from production. No production credentials are needed to run tests.

## Live operation (only after integration testing)

The production mode can submit real-money orders. Review the code, verify eligibility and account permissions, reconcile your account, use a dedicated account/subaccount, check actual fee terms, and test order mapping, fills, expiration and cancellation in demo first. Set the environment variables to production credentials only when you deliberately switch to live. Start with smaller size and a reserve cap, e.g. `python bot.py --mode live --confirm-live --qty 10 --max-daily-reserve 4`. The full strategy uses `--qty 100 --max-daily-reserve 40`. The default mode never chooses production. Use only one instance per account and state path; do not manually enter overlapping trades. The program is not a substitute for monitoring the exchange. An optional lower reserve cap can enforce a smaller budget but reduces the number of attempted slots. The proposed pitch's $10 daily loss and $25 drawdown limits are not implemented as P&L-based limits; the reserve cap is a separate control. Do not treat this as production-ready without end-to-end testing and additional risk controls.

## Operation and recovery

- `python bot.py --help` lists flags. Default poll interval 2 seconds; default opening grace 60 seconds. Keep the terminal open or use a supervised service with reliable network and accurate system clock. It does not run inside ChatGPT. Ctrl+C requests shutdown and best-effort cancellation of known resting orders. Confirm cancellation in Kalshi manually. Exchange-side expiration is a fallback, not a guarantee of zero execution risk.
- Logs show submissions, cancellations and settlement. `state/demo.json` and `state/live.json` store each market, its intended and actual order IDs, fill quantities, reported fees, modeled limit-price P&L and locked days. Keep the state file and its backups; don't move, delete, or reset it while positions or orders are unresolved. FileLock prevents two processes from sharing one state file; separate paths cannot protect against each other. The state is bound to mode, API key ID hash, subaccount and quantity. Changing size or rotating keys requires a reviewed migration after all orders are reconciled; do not reset state mid-session.
- If a POST times out or the exchange rejects it, the recorded intent remains unresolved until an order with its unique client ID appears. This intentionally favors no duplicate order over automatic recovery. If it never appears, stop the process, review the exchange's order history and positions and reconcile the intent manually before a reviewed state repair; don't simply delete the file. If a cancellation fails, inspect the exchange; the bot cannot guarantee cancellation when disconnected. The server expiration is still attached to submitted orders.
- The bot uses REST polling; matching-engine state may be ahead of API reads. A WebSocket user-order/fill stream and broker-side risk controls are recommended for a production deployment. No guarantee of 100-contract fills, simultaneous submissions, settlement timing or positive returns.

## Files

- `bot.py`: scheduling, signed API client, order placement/reconciliation, daily lock, state persistence.
- `test_bot.py`: eleven deterministic offline tests (no API credentials or network required).
- `requirements.txt`: Python dependencies.
- `.gitignore`: ignore state, virtual environments, credentials and logs.

## API references (checked December 7, 2026)

- https://docs.kalshi.com/getting_started/api_keys
- https://docs.kalshi.com/getting_started/demo_env
- https://docs.kalshi.com/api-reference/orders/create-order-v2
- https://docs.kalshi.com/api-reference/orders/cancel-order-v2
- https://docs.kalshi.com/api-reference/orders/get-orders
- https://docs.kalshi.com/api-reference/market/get-market
- https://docs.kalshi.com/api-reference/market/get-markets

## Read-only research and paper simulation

`collector.py`, `candle_scan.py`, `candle_prelim.py`, `backtest.py`, and `paper.py` are separate from the authenticated `bot.py` above. They use public market data only and never submit orders. Python 3.10+ and the standard library are sufficient for these scripts.

The local, Git-ignored `data/kalshi_compact.sqlite3` contains 2,848 settled markets and 42,720 minute candles for November 10–December 9, 2026 UTC. Its 1¢ trade backfill is complete for 559 markets. The candle analysis excludes partial edge evenings, leaving 29 complete Eastern evenings and a December 1–8 chronological holdout.

```bash
# Existing local candles; no API calls.
python3 candle_prelim.py --start 2026-11-10 --end 2026-12-09 --oos-start 2026-12-01
# Trade-based backtest only on markets whose 1¢ trade download finished.
python3 backtest.py --start 2026-11-10 --end 2026-12-09 --evening-start 2026-11-10 --evening-end 2026-12-08 --oos-start 2026-12-01 --require-kind trades_candidate_0.01 --quantity 100
# Read-only live paper simulation, 10 contracts per bid by default.
python3 paper.py --db data/paper_evening.sqlite3 --interval 15
python3 -m unittest discover -s tests -v
```

The candle analysis reports two distinct assumptions: the presentation's one assumed $1 fill per unlocked market, and a first-touch scenario that skips same-minute YES/NO ties. Neither verifies executable fills. `collector.py --candidate-only` can resume the 1¢ trade backfill using stored candles; `candle_scan.py` batches candle requests. The trade backtest applies price, taker direction, configurable queue ahead, participation, and fees before simulating a fill. These are still estimates, not evidence of queue position or our own fills.

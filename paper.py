"""Read-only polling paper trader; never submits orders."""
import argparse
import json
import sqlite3
import time
from datetime import datetime, timezone
from decimal import Decimal
from urllib.error import HTTPError

from backtest import arguments, config, evening, report, simulate
from collector import TradeAPI, pages, save_market, setup


def locked_for_evening(states, key):
    return bool(key) and any(r.get('evening') == key and r['pnl'] is not None and
                             Decimal(r['fills'].get(r['result'], '0')) > 0 for r in states)


def poll(api, db, cfg):
    db.row_factory = sqlite3.Row
    live = {}
    for batch in pages(api, '/markets', 'markets', {'series_ticker': 'KXBTC15M', 'status': 'open', 'limit': 100}):
        for market in batch:
            if evening(market):
                live[market['ticker']] = market
    tracked = [r[0] for r in db.execute("SELECT ticker FROM paper_state WHERE settled=0")]
    for ticker in tracked:
        if ticker not in live:
            try:
                live[ticker] = api.get('/markets/' + ticker, {})['market']
            except HTTPError as exc:
                if exc.code != 404:
                    raise
                live[ticker] = api.get('/historical/markets/' + ticker, {})['market']
    for ticker, market in sorted(live.items(), key=lambda item: item[1]['open_time'] or ''):
        now = datetime.now(timezone.utc).isoformat()
        old = db.execute('SELECT first_seen,state,updated_at FROM paper_state WHERE ticker=?', (ticker,)).fetchone()
        first_seen = old[0] or now if old else now
        save_market(db, market, '/markets')
        since = old[2] if old else first_seen
        params = {'ticker': ticker, 'limit': 1000, 'is_block_trade': 'false',
                  'min_ts': int(datetime.fromisoformat(since).timestamp()) - 2}
        for batch in pages(api, '/markets/trades', 'trades', params):
            for t in batch:
                db.execute('''INSERT OR IGNORE INTO trades(trade_id,ticker,created_time,yes_price_dollars,no_price_dollars,count_fp,source,taker_outcome_side,taker_book_side)
                    VALUES(?,?,?,?,?,?,?,?,?)''',
                    (t['trade_id'], ticker, t.get('created_time'), t.get('yes_price_dollars'), t.get('no_price_dollars'),
                     t.get('count_fp'), '/markets/trades', t.get('taker_outcome_side') or t.get('taker_side'), t.get('taker_book_side')))
        db.commit()
        trades = db.execute('SELECT * FROM trades WHERE ticker=? ORDER BY created_time', (ticker,)).fetchall()
        key = evening(market)
        states = [json.loads(state) for (state,) in db.execute('SELECT state FROM paper_state')]
        locked = locked_for_evening(states, key)
        placed = json.loads(old[1])['placed'] if old else bool(key and not locked)
        item = simulate(market, trades, cfg, placed, datetime.fromisoformat(first_seen))
        db.execute('''INSERT INTO paper_state(ticker,updated_at,settled,state) VALUES(?,?,?,?)
            ON CONFLICT(ticker) DO UPDATE SET updated_at=excluded.updated_at,settled=excluded.settled,state=excluded.state''',
            (ticker, now, int(item['pnl'] is not None), json.dumps(item)))
        db.execute('UPDATE paper_state SET first_seen=? WHERE ticker=?', (first_seen, ticker))
        if not old or json.loads(old[1]) != item:
            db.execute('INSERT INTO paper_events(ticker,at,state) VALUES(?,?,?)', (ticker, now, json.dumps(item)))
        db.commit()
        print(json.dumps(item), flush=True)
    states = [json.loads(r[0]) for r in db.execute('SELECT state FROM paper_state ORDER BY ticker')]
    print(json.dumps({k: v for k, v in report(states).items() if k != 'by_market'}), flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    arguments(p)
    p.set_defaults(quantity=Decimal('10'))
    p.add_argument('--interval', type=int, default=15, help='Polling interval in seconds')
    p.add_argument('--once', action='store_true')
    args = p.parse_args()
    cfg = config(args)
    if args.interval < 1:
        p.error('Interval must be positive')
    args.db.parent.mkdir(parents=True, exist_ok=True)
    api = TradeAPI()
    api.check_connection()
    with sqlite3.connect(args.db) as db:
        setup(db)
        db.execute('''CREATE TABLE IF NOT EXISTS paper_state (
            ticker TEXT PRIMARY KEY, updated_at TEXT NOT NULL, settled INTEGER NOT NULL, state TEXT NOT NULL,
            first_seen TEXT)''')
        if 'first_seen' not in {r[1] for r in db.execute('PRAGMA table_info(paper_state)')}:
            db.execute('ALTER TABLE paper_state ADD COLUMN first_seen TEXT')
        db.execute('''CREATE TABLE IF NOT EXISTS paper_events (
            id INTEGER PRIMARY KEY, ticker TEXT NOT NULL, at TEXT NOT NULL, state TEXT NOT NULL)''')
        db.commit()
        while True:
            poll(api, db, cfg)
            if args.once:
                break
            time.sleep(args.interval)


if __name__ == '__main__':
    main()

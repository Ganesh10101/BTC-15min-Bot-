"""Read-only Kalshi KXBTC15M historical collector."""
import argparse
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from data_collector import TradeAPI

BASE = 'https://external-api.kalshi.com/trade-api/v2'


def utc(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def setup(db):
    db.executescript(Path(__file__).with_name('schema.sql').read_text())
    columns = {r[1] for r in db.execute('PRAGMA table_info(trades)')}
    for name in ('taker_outcome_side', 'taker_book_side'):
        if name not in columns:
            db.execute(f'ALTER TABLE trades ADD COLUMN {name} TEXT')
    db.commit()


def pages(api, endpoint, key, params):
    cursor = None
    seen = set()
    while True:
        query = dict(params)
        if cursor:
            query['cursor'] = cursor
        response = api.get(endpoint, query)
        yield response[key]
        cursor = response.get('cursor')
        if not cursor:
            return
        if cursor in seen:
            raise RuntimeError(f'Repeated cursor at {endpoint}')
        seen.add(cursor)


def discover(api, start, end):
    found = {}
    low = int(datetime.combine(start, datetime.min.time(), timezone.utc).timestamp())
    high = int(datetime.combine(end + timedelta(days=1), datetime.min.time(), timezone.utc).timestamp()) - 1
    sources = [('/markets', {'series_ticker': 'KXBTC15M', 'min_close_ts': low, 'max_close_ts': high, 'limit': 1000})]
    cutoff = utc(api.get('/historical/cutoff', {})['market_settled_ts']).date()
    if start <= cutoff:
        sources.append(('/historical/markets', {'series_ticker': 'KXBTC15M', 'limit': 1000}))
    for endpoint, params in sources:
        for batch in pages(api, endpoint, 'markets', params):
            for market in batch:
                close = market.get('close_time')
                if close and start <= utc(close).date() <= end:
                    found[market['ticker']] = (market, endpoint)
    return found


def save_market(db, market, source):
    now = datetime.now(timezone.utc).isoformat()
    db.execute('''INSERT INTO markets(ticker,series_ticker,open_time,close_time,settlement_ts,status,result,source,fetched_at,raw_json)
        VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(ticker) DO UPDATE SET
        open_time=excluded.open_time,close_time=excluded.close_time,
        status=excluded.status,result=excluded.result,settlement_ts=excluded.settlement_ts,
        source=excluded.source,fetched_at=excluded.fetched_at,raw_json=excluded.raw_json''',
        (market['ticker'], 'KXBTC15M', market.get('open_time'), market['close_time'], market.get('settlement_ts'),
         market.get('status'), market.get('result'), source, now, json.dumps(market)))
    db.commit()


def collect_trades(api, db, ticker, endpoint, max_price):
    complete = db.execute("SELECT 1 FROM completed WHERE kind='trades' AND ticker=?", (ticker,)).fetchone()
    missing_direction = db.execute('SELECT 1 FROM trades WHERE ticker=? AND taker_book_side IS NULL LIMIT 1', (ticker,)).fetchone()
    if complete and not missing_direction:
        return 0
    trade_endpoint = '/historical/trades' if endpoint.startswith('/historical') else '/markets/trades'
    count = 0
    for batch in pages(api, trade_endpoint, 'trades', {'ticker': ticker, 'limit': 1000, 'is_block_trade': 'false'}):
        for trade in batch:
            if trade.get('ticker') != ticker:
                continue
            yes = trade.get('yes_price_dollars')
            no = trade.get('no_price_dollars')
            if not ((yes is not None and float(yes) <= max_price) or (no is not None and float(no) <= max_price)):
                continue
            db.execute('''INSERT INTO trades(trade_id,ticker,created_time,yes_price_dollars,no_price_dollars,count_fp,source,taker_outcome_side,taker_book_side)
                VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(trade_id) DO UPDATE SET
                taker_outcome_side=excluded.taker_outcome_side,taker_book_side=excluded.taker_book_side''',
                (trade['trade_id'], ticker, trade.get('created_time'), yes, no, trade.get('count_fp'), trade_endpoint,
                 trade.get('taker_outcome_side') or trade.get('taker_side'), trade.get('taker_book_side')))
            count += 1
        db.commit()
    db.execute("INSERT OR REPLACE INTO completed(kind,ticker,completed_at) VALUES('trades',?,?)",
               (ticker, datetime.now(timezone.utc).isoformat()))
    db.commit()
    return count


def collect_candidates(api, db, market, endpoint):
    ticker = market['ticker']
    kind = 'trades_candidate_0.01'
    if db.execute('SELECT 1 FROM completed WHERE kind=? AND ticker=?', (kind, ticker)).fetchone():
        return
    start = int(utc(market['open_time']).timestamp())
    end = int(utc(market['close_time']).timestamp())
    candle_endpoint = (f'/historical/markets/{ticker}/candlesticks' if endpoint.startswith('/historical')
                       else f'/series/KXBTC15M/markets/{ticker}/candlesticks')
    stored = db.execute('SELECT raw_json FROM candles WHERE ticker=? ORDER BY end_period_ts', (ticker,)).fetchall()
    candles = [json.loads(row[0]) for row in stored] if len(stored) == 15 else []
    if not candles:
        candles = api.get(candle_endpoint, {'start_ts': start, 'end_ts': end, 'period_interval': 1})['candlesticks']
    if len(candles) != 15:
        raise RuntimeError(f'{ticker}: expected 15 minute candles, got {len(candles)}')
    trade_endpoint = '/historical/trades' if endpoint.startswith('/historical') else '/markets/trades'
    for candle in candles:
        minute_end = candle['end_period_ts']
        price = candle.get('price') or {}
        low = price.get('low_dollars')
        high = price.get('high_dollars')
        if not ((low is not None and float(low) <= 0.01) or
                (high is not None and float(high) >= 0.99)):
            continue
        params = {'ticker': ticker, 'limit': 1000, 'is_block_trade': 'false',
                  'min_ts': minute_end - 60, 'max_ts': minute_end}
        for batch in pages(api, trade_endpoint, 'trades', params):
            for trade in batch:
                if trade.get('ticker') != ticker:
                    continue
                yes = trade.get('yes_price_dollars')
                no = trade.get('no_price_dollars')
                if not ((yes is not None and Decimal(yes) == Decimal('0.01')) or
                        (no is not None and Decimal(no) == Decimal('0.01'))):
                    continue
                db.execute('''INSERT INTO trades(trade_id,ticker,created_time,yes_price_dollars,no_price_dollars,count_fp,source,taker_outcome_side,taker_book_side)
                    VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(trade_id) DO UPDATE SET
                    taker_outcome_side=excluded.taker_outcome_side,taker_book_side=excluded.taker_book_side''',
                    (trade['trade_id'], ticker, trade.get('created_time'), yes, no, trade.get('count_fp'),
                     trade_endpoint, trade.get('taker_outcome_side') or trade.get('taker_side'), trade.get('taker_book_side')))
            db.commit()
    db.execute('INSERT OR REPLACE INTO completed(kind,ticker,completed_at) VALUES(?,?,?)',
               (kind, ticker, datetime.now(timezone.utc).isoformat()))
    db.commit()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
    p.add_argument('--start', type=date.fromisoformat, default=yesterday - timedelta(days=29))
    p.add_argument('--end', type=date.fromisoformat, default=yesterday)
    p.add_argument('--db', type=Path, default=Path('data/kalshi_compact.sqlite3'))
    p.add_argument('--max-price', type=float, default=0.10)
    p.add_argument('--candidate-only', action='store_true', help='Collect all 1-cent trade minutes using 1-minute price candles')
    p.add_argument('--ca-bundle', type=Path)
    p.add_argument('--requests-per-second', type=float, default=5)
    p.add_argument('--workers', type=int, default=4, help='Parallel market downloads in candidate-only mode')
    args = p.parse_args()
    if args.start > args.end or not 0 < args.max_price < 1 or args.requests_per_second <= 0 or args.workers < 1:
        p.error('Invalid dates or max price')
    args.db.parent.mkdir(parents=True, exist_ok=True)
    api = TradeAPI(ca_bundle=args.ca_bundle, requests_per_second=args.requests_per_second)
    api.check_connection()
    with sqlite3.connect(args.db) as db:
        setup(db)
        markets = discover(api, args.start, args.end)
        print(f'Discovered {len(markets)} markets')
        ordered = sorted(markets.items(), key=lambda item: item[1][0]['close_time'])
        for ticker, (market, endpoint) in ordered:
            save_market(db, market, endpoint)
        print('Market metadata saved', flush=True)
        if args.candidate_only:
            def download(item):
                ticker, (market, endpoint) = item
                with closing(sqlite3.connect(args.db, timeout=60)) as worker_db:
                    collect_candidates(api, worker_db, market, endpoint)
                return ticker
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                futures = [pool.submit(download, item) for item in ordered]
                for i, future in enumerate(as_completed(futures), 1):
                    future.result()
                    if i % 50 == 0 or i == len(ordered):
                        print(f'{i}/{len(ordered)} markets processed', flush=True)
        else:
            for i, (ticker, (market, endpoint)) in enumerate(ordered, 1):
                collect_trades(api, db, ticker, endpoint, args.max_price)
                if i % 10 == 0 or i == len(ordered):
                    print(f'{i}/{len(ordered)} markets processed', flush=True)


if __name__ == '__main__':
    main()

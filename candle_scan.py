"""Batch-download minute candles for a fast, fill-agnostic 1-cent screen."""
import argparse
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from collector import TradeAPI, setup, utc


def chunks(items, size):
    group = []
    for item in items:
        proposed = group + [item]
        span = (utc(proposed[-1][2]) - utc(proposed[0][1])).total_seconds() / 60
        if group and (len(proposed) > size or len(proposed) * span > 9000):
            yield group
            group = [item]
        else:
            group = proposed
    if group:
        yield group


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--start', required=True, help='Inclusive UTC close date')
    p.add_argument('--end', required=True, help='Inclusive UTC close date')
    p.add_argument('--db', type=Path, default=Path('data/kalshi_compact.sqlite3'))
    args = p.parse_args()
    end = (datetime.fromisoformat(args.end) + timedelta(days=1)).date().isoformat()
    api = TradeAPI(requests_per_second=5)
    api.check_connection()
    with sqlite3.connect(args.db) as db:
        setup(db)
        markets = db.execute('''SELECT ticker,open_time,close_time FROM markets
            WHERE series_ticker='KXBTC15M' AND close_time>=? AND close_time<? ORDER BY close_time''',
            (args.start, end)).fetchall()
        missing = [m for m in markets if db.execute('SELECT count(*) FROM candles WHERE ticker=?', (m[0],)).fetchone()[0] != 15]
        for group in chunks(missing, 20):
            params = {'market_tickers': ','.join(m[0] for m in group),
                      'start_ts': int(utc(group[0][1]).timestamp()) + 60,
                      'end_ts': int(utc(group[-1][2]).timestamp()), 'period_interval': 1}
            response = api.get('/markets/candlesticks', params)
            by_ticker = {entry['market_ticker']: entry['candlesticks'] for entry in response['markets']}
            for ticker, opened, closed in group:
                first = int(utc(opened).timestamp())
                last = int(utc(closed).timestamp())
                candles = [c for c in by_ticker.get(ticker, []) if first < c['end_period_ts'] <= last]
                if len(candles) != 15:
                    raise RuntimeError(f'{ticker}: batch returned {len(candles)} candles, expected 15')
                for candle in candles:
                    ts = candle['end_period_ts']
                    end_time = datetime.fromtimestamp(ts, timezone.utc).isoformat()
                    db.execute('''INSERT OR REPLACE INTO candles
                        (ticker,end_period_ts,end_time,yes_bid_close,yes_ask_close,price_close,volume_fp,source,fetched_at,raw_json)
                        VALUES(?,?,?,?,?,?,?,?,?,?)''',
                        (ticker, ts, end_time, (candle.get('yes_bid') or {}).get('close_dollars'),
                         (candle.get('yes_ask') or {}).get('close_dollars'),
                         (candle.get('price') or {}).get('close_dollars'), candle.get('volume_fp'),
                         '/markets/candlesticks', datetime.now(timezone.utc).isoformat(), json.dumps(candle)))
                db.execute("INSERT OR REPLACE INTO completed(kind,ticker,completed_at) VALUES('candles',?,?)",
                           (ticker, datetime.now(timezone.utc).isoformat()))
            db.commit()
            done = db.execute('''SELECT count(*) FROM completed c JOIN markets m ON m.ticker=c.ticker
                WHERE c.kind='candles' AND m.close_time>=? AND m.close_time<?''',
                (args.start, end)).fetchone()[0]
            print(f'Candles: {done}/{len(markets)} markets', flush=True)


if __name__ == '__main__':
    main()

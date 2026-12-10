"""Conservative trade-print backtest for resting Kalshi YES/NO bids."""
import argparse
import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

D = Decimal
EASTERN = ZoneInfo('America/New_York')


def dt(s):
    return datetime.fromisoformat(s.replace('Z', '+00:00'))


def evening(market):
    opened = dt(market['open_time']) if market['open_time'] else dt(market['close_time']) - timedelta(minutes=15)
    local = opened.astimezone(EASTERN)
    return local.date().isoformat() if (17, 0) <= (local.hour, local.minute) <= (21, 45) else None


@dataclass
class Config:
    yes: D = D('0.01')
    no: D = D('0.01')
    quantity: D = D('100')
    entry_seconds: int = 0
    cancel_seconds: int = 900
    cancel_on_fill_seconds: int = 0
    queue_ahead: D = D('0')
    participation: D = D('0.1')
    fee_per_contract: D = D('0')
    exit_mode: str = 'settlement'


def eligible_trade(trade, side, price):
    # Resting BUY is hit by a taker selling the same outcome into bids.
    return (trade['taker_outcome_side'] == side and trade['taker_book_side'] == 'bid'
            and trade[f'{side}_price_dollars'] is not None
            and D(trade[f'{side}_price_dollars']) <= price)


def simulate(market, trades, cfg, placed=True, earliest_entry=None):
    opened = dt(market['open_time']) if market['open_time'] else dt(market['close_time']) - timedelta(minutes=15)
    entry = max(opened + timedelta(seconds=cfg.entry_seconds), earliest_entry) if earliest_entry else opened + timedelta(seconds=cfg.entry_seconds)
    deadline = min(entry + timedelta(seconds=cfg.cancel_seconds), dt(market['close_time']))
    orders = {side: {'price': getattr(cfg, side), 'remaining': cfg.quantity, 'queue': cfg.queue_ahead}
              for side in ('yes', 'no') if getattr(cfg, side) > 0}
    fills = defaultdict(lambda: D('0'))
    first_fill = None
    if placed:
        for trade in sorted(trades, key=lambda t: t['created_time'] or ''):
            if not trade['created_time']:
                continue
            when = dt(trade['created_time'])
            if when < entry or when >= deadline:
                continue
            for side, order in orders.items():
                if order['remaining'] <= 0 or not eligible_trade(trade, side, order['price']):
                    continue
                if first_fill and first_fill[1] != side and when >= first_fill[0] + timedelta(seconds=cfg.cancel_on_fill_seconds):
                    continue
                volume = D(trade['count_fp'] or '0') * cfg.participation
                available = max(D('0'), volume - order['queue'])
                order['queue'] = max(D('0'), order['queue'] - volume)
                fill = min(order['remaining'], available)
                if fill > 0:
                    fills[side] += fill
                    order['remaining'] -= fill
                    if first_fill is None:
                        first_fill = (when, side)
    result = market['result']
    settled = result in ('yes', 'no')
    cost = sum((fills[s] * orders[s]['price'] for s in orders), D('0'))
    fee = sum(fills.values(), D('0')) * cfg.fee_per_contract
    payout = fills[result] if settled else D('0')
    pnl = payout - cost - fee if settled else None
    return {'ticker': market['ticker'], 'close_time': market['close_time'], 'result': result,
            'evening': evening(market),
            'placed': placed, 'fills': {s: str(fills[s]) for s in orders}, 'cost': str(cost),
            'fee': str(fee), 'payout': str(payout) if settled else None,
            'pnl': str(pnl) if pnl is not None else None,
            'first_fill_time': first_fill[0].isoformat() if first_fill else None}


def rows(db, start=None, end=None, require_kind=None):
    db.row_factory = sqlite3.Row
    query = 'SELECT * FROM markets WHERE series_ticker=?'
    params = ['KXBTC15M']
    if require_kind:
        query += ' AND EXISTS (SELECT 1 FROM completed c WHERE c.ticker=markets.ticker AND c.kind=?)'
        params.append(require_kind)
    if start:
        query += ' AND close_time>=?'
        params.append(start)
    if end:
        query += ' AND close_time<?'
        params.append(end)
    query += ' ORDER BY close_time,ticker'
    for market in db.execute(query, params):
        trades = db.execute('SELECT * FROM trades WHERE ticker=? ORDER BY created_time', (market['ticker'],)).fetchall()
        yield market, trades


def evaluate(db, cfg, start=None, end=None, require_kind=None, evening_start=None, evening_end=None):
    results = []
    pending_wins = []
    for market, trades in rows(db, start, end, require_kind):
        key = evening(market)
        if key is None or (evening_start and key < evening_start) or (evening_end and key > evening_end):
            continue
        opened = dt(market['open_time']) if market['open_time'] else dt(market['close_time']) - timedelta(minutes=15)
        decision_time = opened + timedelta(seconds=cfg.entry_seconds)
        placed = not any(win_key == key and settled_at <= decision_time for win_key, settled_at in pending_wins)
        item = simulate(market, trades, cfg, placed)
        results.append(item)
        if placed and market['result'] in ('yes', 'no') and D(item['fills'].get(market['result'], '0')) > 0:
            pending_wins.append((key, dt(market['settlement_ts'] or market['close_time'])))
    return report(results)


def report(results):
    settled = [r for r in results if r['pnl'] is not None]
    cost = sum((D(r['cost']) + D(r['fee']) for r in settled), D('0'))
    pnl = sum((D(r['pnl']) for r in settled), D('0'))
    filled = [r for r in settled if any(D(v) > 0 for v in r['fills'].values())]
    equity = peak = drawdown = D('0')
    daily = defaultdict(lambda: D('0'))
    for r in settled:
        equity += D(r['pnl'])
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
        daily[r.get('evening') or r['close_time'][:10]] += D(r['pnl'])
    return {'markets': len(results), 'settled_markets': len(settled), 'filled_markets': len(filled),
            'winning_markets': sum(D(r['pnl']) > 0 for r in filled),
            'win_rate': str(D(sum(D(r['pnl']) > 0 for r in filled)) / len(filled)) if filled else None,
            'net_pnl': str(pnl), 'roi': str(pnl / cost) if cost else None,
            'max_drawdown': str(drawdown), 'daily_pnl': {k: str(v) for k, v in sorted(daily.items())},
            'by_market': results}


def arguments(p):
    p.add_argument('--db', type=Path, default=Path('data/kalshi_compact.sqlite3'))
    for name, default in [('yes', '0.01'), ('no', '0.01'), ('quantity', '100'),
                          ('queue-ahead', '0'), ('participation', '0.1'), ('fee-per-contract', '0')]:
        p.add_argument('--' + name, type=D, default=D(default))
    for name, default in [('entry-seconds', 0), ('cancel-seconds', 900),
                          ('cancel-on-fill-seconds', 0)]:
        p.add_argument('--' + name, type=int, default=default)
    p.add_argument('--exit-mode', choices=['settlement'], default='settlement')


def config(args):
    cfg = Config(**{k: getattr(args, k) for k in Config.__dataclass_fields__})
    if not (D('0') <= cfg.participation <= D('1')) or cfg.quantity <= 0 or cfg.queue_ahead < 0 or cfg.fee_per_contract < 0:
        raise ValueError('Invalid quantity, participation, queue or fee')
    if any(getattr(cfg, k) < 0 for k in ('entry_seconds', 'cancel_seconds', 'cancel_on_fill_seconds')):
        raise ValueError('Timing must be nonnegative')
    if not all(D('0') <= getattr(cfg, s) < D('1') for s in ('yes', 'no')):
        raise ValueError('Prices must be in [0,1)')
    return cfg


def main():
    p = argparse.ArgumentParser(description=__doc__)
    arguments(p)
    p.add_argument('--start', help='Inclusive UTC close date, YYYY-MM-DD')
    p.add_argument('--end', help='Inclusive UTC close date, YYYY-MM-DD')
    p.add_argument('--oos-start', help='Chronological holdout start date; reports train and holdout separately')
    p.add_argument('--evening-start', help='First Eastern evening date, inclusive')
    p.add_argument('--evening-end', help='Last Eastern evening date, inclusive')
    p.add_argument('--require-kind', choices=['trades', 'trades_candidate_0.01'],
                   help='Include only markets with this completed download marker')
    p.add_argument('--out', type=Path)
    args = p.parse_args()
    cfg = config(args)
    if args.require_kind == 'trades_candidate_0.01' and max(cfg.yes, cfg.no) > D('0.01'):
        p.error('Candidate-only downloads support only bids at or below 0.01')
    end = (datetime.fromisoformat(args.end) + timedelta(days=1)).date().isoformat() if args.end else None
    with sqlite3.connect(args.db) as db:
        if args.oos_start:
            all_results = evaluate(db, cfg, args.start, end, args.require_kind,
                                   args.evening_start, args.evening_end)['by_market']
            output = {'train': report([r for r in all_results if r['evening'] < args.oos_start]),
                      'holdout': report([r for r in all_results if r['evening'] >= args.oos_start])}
        else:
            output = evaluate(db, cfg, args.start, end, args.require_kind,
                              args.evening_start, args.evening_end)
    serialized = json.dumps(output, indent=2) + '\n'
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(serialized)
    else:
        print(serialized, end='')


if __name__ == '__main__':
    main()

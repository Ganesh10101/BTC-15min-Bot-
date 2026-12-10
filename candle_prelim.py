"""One Win, One Evening on minute candles; fills are assumptions, not executions."""
import argparse
import json
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from decimal import Decimal as D

from backtest import dt, evening


def first_touch(candles):
    for raw, in candles:
        price = (json.loads(raw).get('price') or {})
        yes = price.get('low_dollars') is not None and D(price['low_dollars']) <= D('0.01')
        no = price.get('high_dollars') is not None and D(price['high_dollars']) >= D('0.99')
        if yes or no:
            return ('yes' if yes and not no else 'no' if no and not yes else None), yes and no
    return None, False


def load_markets(db, start, end):
    db.row_factory = sqlite3.Row
    markets = db.execute('''SELECT * FROM markets WHERE series_ticker='KXBTC15M'
        AND close_time>=? AND close_time<? ORDER BY close_time,ticker''', (start, end)).fetchall()
    counts = Counter(evening(m) for m in markets if evening(m))
    complete = {key for key, count in counts.items() if count == 20}
    rows = []
    for m in markets:
        key = evening(m)
        if key not in complete:
            continue
        candles = db.execute('SELECT raw_json FROM candles WHERE ticker=? ORDER BY end_period_ts', (m['ticker'],)).fetchall()
        if len(candles) != 15 or m['result'] not in ('yes', 'no'):
            raise RuntimeError(f'Incomplete candles or settlement: {m["ticker"]}')
        side, ambiguous = first_touch(candles)
        rows.append({'evening': key, 'open': dt(m['open_time']),
                     'settled': dt(m['settlement_ts'] or m['close_time']),
                     'result': m['result'], 'side': side, 'ambiguous': ambiguous})
    return rows, sorted(complete), {key: count for key, count in counts.items() if key not in complete}


def summary(rows):
    cost = sum((r['cost'] for r in rows), D('0'))
    fees = sum((r['fee'] for r in rows), D('0'))
    pnl = sum((r['pnl'] for r in rows), D('0'))
    equity = peak = drawdown = D('0')
    daily = defaultdict(lambda: {'entries': 0, 'wins': 0, 'pnl': D('0')})
    for r in rows:
        equity += r['pnl']
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
        daily[r['evening']]['entries'] += int(r['entered'])
        daily[r['evening']]['wins'] += int(r['won'])
        daily[r['evening']]['pnl'] += r['pnl']
    return {'evenings': len(daily), 'eligible_markets': len(rows),
            'candidate_wins': sum(r['candidate_win'] for r in rows),
            'ambiguous_first_touch': sum(r['ambiguous'] for r in rows),
            'no_touch': sum(r['side'] is None and not r['ambiguous'] for r in rows),
            'entries': sum(r['entered'] for r in rows), 'winning_entries': sum(r['won'] for r in rows),
            'entry_cost': str(cost), 'fees': str(fees), 'net_pnl': str(pnl),
            'roi': str(pnl / (cost + fees)) if cost + fees else None,
            'max_drawdown': str(drawdown),
            'daily': {key: {'entries': value['entries'], 'wins': value['wins'], 'pnl': str(value['pnl'])}
                      for key, value in sorted(daily.items())}}


def run(rows, method, quantity, fee, holdout):
    wins = defaultdict(list)
    results = []
    for row in rows:
        key = row['evening']
        locked = any(settled <= row['open'] for settled in wins[key])
        if method == 'presentation':
            side = row['side'] or 'yes'  # Fixed tie/no-touch convention; never use outcome to pick a side.
        else:
            side = row['side']  # Ambiguous first-minute ordering produces no assumed fill.
        entered = bool(side and not locked)
        won = entered and side == row['result']
        if won:
            wins[key].append(row['settled'])
        cost = quantity * D('0.01') if entered else D('0')
        charge = quantity * fee if entered else D('0')
        payout = quantity if won else D('0')
        results.append({**row, 'entered': entered, 'won': won,
                        'candidate_win': row['side'] == row['result'],
                        'cost': cost, 'fee': charge, 'pnl': payout - cost - charge})
    return {'train': summary([r for r in results if r['evening'] < holdout]),
            'holdout': summary([r for r in results if r['evening'] >= holdout])}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db', default='data/kalshi_compact.sqlite3')
    p.add_argument('--start', required=True, help='Inclusive UTC market close date')
    p.add_argument('--end', required=True, help='Inclusive UTC market close date')
    p.add_argument('--oos-start', required=True, help='First holdout Eastern evening date')
    p.add_argument('--quantity', type=D, default=D('100'))
    p.add_argument('--fee-per-contract', type=D, default=D('0'))
    args = p.parse_args()
    if args.quantity <= 0 or args.fee_per_contract < 0:
        p.error('Quantity must be positive and fee nonnegative')
    end = (datetime.fromisoformat(args.end) + timedelta(days=1)).date().isoformat()
    with sqlite3.connect(args.db) as db:
        rows, complete, excluded = load_markets(db, args.start, end)
    output = {'assumptions': {'quantity_per_side': str(args.quantity),
              'fee_per_contract': str(args.fee_per_contract),
              'presentation': 'One assumed 1-cent fill per eligible market; first candle touch picks the side, YES breaks ties or no-touch. This is the presented $1 stake when quantity=100.',
              'candle_touch': 'One assumed fill only after an unambiguous first 1-cent candle touch; opposite side canceled. Minute data cannot prove fill or order sequence.'},
              'complete_evenings': len(complete), 'excluded_partial_evenings': excluded,
              'presentation': run(rows, 'presentation', args.quantity, args.fee_per_contract, args.oos_start),
              'candle_touch': run(rows, 'candle_touch', args.quantity, args.fee_per_contract, args.oos_start)}
    print(json.dumps(output, indent=2))


if __name__ == '__main__':
    main()

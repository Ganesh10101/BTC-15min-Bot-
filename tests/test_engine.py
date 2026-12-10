import unittest
import sqlite3
import json
from datetime import datetime, timezone, timedelta
from decimal import Decimal as D

from backtest import Config, eligible_trade, evening, evaluate, report, simulate
from paper import locked_for_evening
from candle_prelim import first_touch, run

MARKET = {'ticker': 'TEST', 'open_time': '2026-11-15T00:00:00Z',
          'close_time': '2026-11-15T00:15:00Z', 'result': 'yes'}


def trade(side='yes', book='bid', second=5, count='10', price='0.01'):
    return {'created_time': f'2026-11-15T00:00:{second:02}Z', 'taker_outcome_side': side,
            'taker_book_side': book, 'yes_price_dollars': price,
            'no_price_dollars': str(D('1') - D(price)), 'count_fp': count}


class EngineTests(unittest.TestCase):
    def test_direction_queue_and_settlement(self):
        cfg = Config(no=D('0'), quantity=D('1'), queue_ahead=D('1'),
                     participation=D('0.2'), fee_per_contract=D('0.001'))
        result = simulate(MARKET, [trade(book='ask'), trade(count='10')], cfg)
        self.assertEqual(result['fills']['yes'], '1')
        self.assertEqual(D(result['pnl']), D('0.989'))
        self.assertFalse(eligible_trade(trade(book=None), 'yes', D('0.01')))

    def test_cancel_opposite_and_no_instant_fill(self):
        cfg = Config(quantity=D('1'), participation=D('1'))
        result = simulate(MARKET, [trade(), trade(side='no', second=8)], cfg)
        self.assertEqual(result['fills']['yes'], '1')
        self.assertEqual(result['fills']['no'], '0')
        self.assertEqual(D(result['pnl']), D('0.99'))

    def test_report_market_accounting(self):
        cfg = Config(no=D('0'), quantity=D('1'), participation=D('1'))
        good = simulate(MARKET, [trade()], cfg)
        bad = simulate({**MARKET, 'ticker': 'OTHER', 'result': 'no',
                        'close_time': '2026-11-15T00:30:00Z'}, [trade()], cfg)
        r = report([good, bad])
        self.assertEqual(r['net_pnl'], '0.98')
        self.assertEqual(r['filled_markets'], 2)
        self.assertEqual(r['winning_markets'], 1)

    def test_evening_win_lock_waits_for_settlement_and_resets(self):
        db = sqlite3.connect(':memory:')
        db.execute('CREATE TABLE markets(ticker TEXT,series_ticker TEXT,open_time TEXT,close_time TEXT,settlement_ts TEXT,result TEXT)')
        db.execute('CREATE TABLE trades(ticker TEXT,created_time TEXT,taker_outcome_side TEXT,taker_book_side TEXT,yes_price_dollars TEXT,no_price_dollars TEXT,count_fp TEXT)')
        for i in range(3):
            start = f'2026-11-15T00:{15*i:02}:00Z'
            close = f'2026-11-15T00:{15*(i+1):02}:00Z'
            settled = f'2026-11-15T00:{15*(i+1):02}:07Z'
            db.execute('INSERT INTO markets VALUES(?,?,?,?,?,?)', (str(i), 'KXBTC15M', start, close, settled, 'yes'))
            db.execute('INSERT INTO trades VALUES(?,?,?,?,?,?,?)',
                       (str(i), f'2026-11-15T00:{15*i:02}:05Z', 'yes', 'bid', '0.01', '0.99', '10'))
        db.execute('INSERT INTO markets VALUES(?,?,?,?,?,?)',
                   ('NEXT', 'KXBTC15M', '2026-11-16T00:00:00Z', '2026-11-16T00:15:00Z',
                    '2026-11-16T00:15:07Z', 'yes'))
        db.execute('INSERT INTO trades VALUES(?,?,?,?,?,?,?)',
                   ('NEXT', '2026-11-16T00:00:05Z', 'yes', 'bid', '0.01', '0.99', '10'))
        result = evaluate(db, Config(no=D('0'), quantity=D('1'), participation=D('1')))
        self.assertEqual([r['placed'] for r in result['by_market']], [True, True, False, True])

    def test_eastern_entry_window(self):
        def key(opened):
            return evening({'open_time': opened, 'close_time': opened})
        self.assertIsNone(key('2026-11-15T21:45:00Z'))  # 4:45 PM ET
        self.assertEqual(key('2026-11-15T22:00:00Z'), '2026-11-15')
        self.assertEqual(key('2026-11-16T02:45:00Z'), '2026-11-15')
        self.assertIsNone(key('2026-11-16T03:00:00Z'))  # 10 PM ET

    def test_paper_win_lock_is_evening_scoped(self):
        states = [{'evening': '2026-11-15', 'pnl': '0.99', 'result': 'yes',
                   'fills': {'yes': '1', 'no': '0'}}]
        self.assertTrue(locked_for_evening(states, '2026-11-15'))
        self.assertFalse(locked_for_evening(states, '2026-11-16'))

    def test_candle_tie_and_settlement_time_lock(self):
        tie = [(json.dumps({'price': {'low_dollars': '0.01', 'high_dollars': '0.99'}}),)]
        self.assertEqual(first_touch(tie), (None, True))
        base = datetime(2026, 11, 15, 22, tzinfo=timezone.utc)
        rows = [{'evening': '2026-11-15', 'open': base + timedelta(minutes=15*i),
                 'settled': base + timedelta(minutes=15*(i+1), seconds=7),
                 'result': 'yes', 'side': 'yes', 'ambiguous': False} for i in range(3)]
        result = run(rows, 'presentation', D('100'), D('0'), '2026-11-16')['train']
        self.assertEqual((result['entries'], result['winning_entries'], result['net_pnl']),
                         (2, 2, '198.00'))


if __name__ == '__main__':
    unittest.main()

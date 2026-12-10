# One Win, One Evening

The strategy is specified in the [README](../README.md). It rests 1¢ YES and NO bids on KXBTC15M markets opening from 5:00 PM through 9:45 PM Eastern Time, cancels the opposite bid after a fill, and holds purchased contracts to settlement. After the first winning settlement of that evening, it stops new entries until the next day's 5:00 PM opening. Size is fixed: 100 contracts per bid in the target model and 10 in the read-only paper pilot.

`candle_prelim.py` compares the presentation's one assumed $1 fill per eligible market with a first-touch candle scenario. Neither establishes actual fills. The collector, backtester, and `paper.py` do not submit orders. The separate authenticated `bot.py` described in the README has opt-in live execution.

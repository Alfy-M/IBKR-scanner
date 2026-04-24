"""Fixed symbol universes used by the scanner and the backtester.

The production scanner reads its live universe from ``universe.txt`` at
the repo root. The backtester, on the other hand, needs a *stable*,
*reproducible* set of tickers so historical results can be compared
across runs. ``sp100`` provides that set.
"""

from .sp100 import SP100_SYMBOLS, BACKTEST_UNIVERSE

__all__ = ["SP100_SYMBOLS", "BACKTEST_UNIVERSE"]

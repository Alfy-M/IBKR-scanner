"""Backtesting subsystem.

Modules
-------
* ``clock``   - ``Clock`` protocol + ``WallClock`` / ``FrozenClock``.
* ``bt_config`` - ``BacktestConfig`` knobs (neutral earnings, ADV-only
  liquidity, etc.).
* ``bt_fetch_daily``  - CLI to seed 2y daily bars + IV for SP100.
* ``bt_fetch_5m``     - CLI to fetch 5m bars for candidates.
* ``bt_fetch_5s``     - CLI to fetch SPY 5s bars for scalper replay.
* ``bt_signal_walk``  - replay scanner over history, write
  ``backtest_candidates``.
* ``bt_replay``       - replay trigger engine + simulate exits,
  write ``backtest_trades``.
* ``bt_scalper_replay`` - replay the SPY scalper over cached 5s bars,
  with synthetic 5s paths as a 5m fallback.
"""

from .clock import Clock, WallClock, FrozenClock
from .bt_config import BacktestConfig

__all__ = ["Clock", "WallClock", "FrozenClock", "BacktestConfig"]

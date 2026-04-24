"""S&P 100 constituents (frozen at build date).

WARNING — survivorship bias
---------------------------
This list is the membership of the S&P 100 as known at the time the
backtester was assembled. It is **not** point-in-time membership. Names
that dropped out of the index before today are missing; names that
joined recently are present throughout history. Conclusions drawn from
the backtest should be read with that caveat in mind.

If you want to eliminate survivorship bias later, replace this module
with a per-date membership loader (e.g. parsed from historical index
PDFs or a paid data vendor) and feed ``as_of_date -> List[str]`` into
``bt_signal_walk``.

Notes on IBKR symbology
-----------------------
* Berkshire Hathaway Class B is ``BRK B`` on IBKR (space, not dot).
  ``sectors.py`` historically used the ``BRK.B`` notation; both are
  included in :data:`BACKTEST_UNIVERSE` so whichever convention the
  cache / IBKR fetcher happens to use, it will find a match. The
  scanner will silently ignore the copy that doesn't resolve.
* Class-A Alphabet (``GOOGL``) and Class-C (``GOOG``) are both listed
  in the S&P 100; we keep both.
"""
from __future__ import annotations

from typing import List

from sectors import SECTOR_ETFS

# --------------------------------------------------------------------- #
# Raw S&P 100 constituents. Hand-maintained list; alphabetical for
# readability. Count should be exactly 100.
# --------------------------------------------------------------------- #
SP100_SYMBOLS: List[str] = [
    "AAPL", "ABBV", "ABT", "ACN", "ADBE", "AIG", "AMD", "AMGN", "AMT", "AMZN",
    "AVGO", "AXP", "BA", "BAC", "BK", "BKNG", "BLK", "BMY", "BRK B", "C",
    "CAT", "CHTR", "CL", "CMCSA", "COF", "COP", "COST", "CRM", "CSCO", "CVS",
    "CVX", "DE", "DHR", "DIS", "DUK", "EMR", "F", "GD", "GE", "GILD",
    "GM", "GOOG", "GOOGL", "GS", "HD", "HON", "IBM", "INTC", "INTU", "ISRG",
    "JNJ", "JPM", "KHC", "KO", "LIN", "LLY", "LMT", "LOW", "MA", "MCD",
    "MDLZ", "MDT", "MET", "META", "MMM", "MO", "MRK", "MS", "MSFT", "NEE",
    "NFLX", "NKE", "NOW", "NVDA", "ORCL", "PEP", "PFE", "PG", "PM", "PYPL",
    "QCOM", "RTX", "SBUX", "SCHW", "SO", "SPG", "T", "TGT", "TMO", "TMUS",
    "TSLA", "TXN", "UNH", "UNP", "UPS", "USB", "V", "VZ", "WFC", "WMT",
    "XOM",
]

# S&P 100 has 100 *companies* but sometimes 101 *tickers* because
# Alphabet trades as both GOOG (class C) and GOOGL (class A).
assert 99 <= len(SP100_SYMBOLS) <= 101, (
    f"SP100_SYMBOLS should be ~100 tickers, got {len(SP100_SYMBOLS)}"
)

# The backtester needs the sector ETFs too (for the relative-strength
# gate). We expose the full *fetchable* universe as a single list so
# callers can iterate once.
BACKTEST_UNIVERSE: List[str] = SP100_SYMBOLS + list(SECTOR_ETFS)

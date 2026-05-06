"""Compute IV rank / percentile over multiple lookback windows.

IBKR exposes a continuous 30-day at-the-money implied-volatility series
through ``reqHistoricalData`` with ``whatToShow='OPTION_IMPLIED_VOLATILITY'``.
We pull ~1 year of daily values and compute IV rank / percentile on
rolling 8, 13, 26 and 52 week windows.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Optional

import numpy as np
import pandas as pd


# Approximate trading days per calendar week.
_TD_PER_WEEK = 5

LOOKBACK_WEEKS = (8, 13, 26, 52)


@dataclass
class IVStats:
    current: Optional[float] = None
    # Dict keyed by lookback weeks -> dict of metrics.
    windows: Dict[int, Dict[str, float]] = field(default_factory=dict)

    def as_flat(self) -> Dict[str, Optional[float]]:
        """Flatten to a record suitable for a pandas row."""
        out: Dict[str, Optional[float]] = {"iv_current": self.current}
        for w in LOOKBACK_WEEKS:
            metrics = self.windows.get(w, {})
            out[f"iv_rank_{w}w"] = metrics.get("iv_rank")
            out[f"iv_pct_{w}w"] = metrics.get("iv_percentile")
            out[f"iv_min_{w}w"] = metrics.get("iv_min")
            out[f"iv_max_{w}w"] = metrics.get("iv_max")
            out[f"iv_med_{w}w"] = metrics.get("iv_median")
        return out


def _iv_rank(current: float, window: pd.Series) -> Optional[float]:
    """(current - min) / (max - min) * 100, over the given window."""
    if window.empty:
        return None
    mn, mx = float(window.min()), float(window.max())
    if mx <= mn:
        # Flat-IV window: no spread to rank against. Return neutral 50
        # rather than None so downstream gates keyed on IV rank don't
        # silently skip the name.
        return 50.0
    return float((current - mn) / (mx - mn) * 100.0)


def _iv_percentile(current: float, window: pd.Series) -> Optional[float]:
    """Share of observations <= current, in percent."""
    if window.empty:
        return None
    return float((window <= current).sum() / len(window) * 100.0)


def compute_iv_stats(iv_series: pd.Series) -> IVStats:
    """Compute IV stats on a daily IV series (as fraction, e.g. 0.32 = 32%).

    IBKR's ``OPTION_IMPLIED_VOLATILITY`` historical series occasionally
    returns bogus trailing values (near-zero placeholder / stale
    feed) that would make the "IV now" read-out nonsensical
    (e.g. 3 % for a stock with 50 % HV20). We therefore pick the
    ``current`` value as the last *plausible* observation
    (≥ 5 % annualized) rather than the raw last row.
    """
    s = iv_series.dropna()
    if s.empty:
        return IVStats()

    # Drop absurdly low values (< 5% annualized) when choosing
    # ``current`` — these are virtually certainly bad ticks.
    plausible = s[s >= 0.05]
    if plausible.empty:
        return IVStats()
    current = float(plausible.iloc[-1])
    stats = IVStats(current=current)

    for weeks in LOOKBACK_WEEKS:
        n = weeks * _TD_PER_WEEK
        if len(s) < max(5, n // 2):
            # Not enough data for this window.
            continue
        window = s.iloc[-n:]
        stats.windows[weeks] = {
            "iv_rank": _iv_rank(current, window),
            "iv_percentile": _iv_percentile(current, window),
            "iv_min": float(window.min()),
            "iv_max": float(window.max()),
            "iv_median": float(window.median()),
        }
    return stats

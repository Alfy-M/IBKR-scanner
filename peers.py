"""Peer / sector confirmation analysis for scanner candidates.

For a given focal symbol we:
  1. Resolve its SPDR sector bucket via ``sectors.SYMBOL_TO_SECTOR``.
  2. Enumerate every OTHER symbol in the same bucket that has bars
     cached locally (``ScannerCache.bars_get``) — no IBKR round-trips,
     the analysis is purely offline so it stays fast when users expand
     detail rows.
  3. For each peer compute:
       - trend regime label (``up`` / ``down`` / ``flat``) using
         :func:`indicators.trend_regime` with SMA50 + slope, so the
         peer card reads exactly like the focal trend cell in the
         main candidate detail.
       - signed % change over 7 / 14 / 30 / 60 / 90 **trading** days
         (i.e. bar-count based — cleaner on a daily OHLCV frame and
         avoids re-indexing through calendar gaps/holidays).
  4. Aggregate a "peers confirm" score per side:
       - CALL confirmation = fraction of peers in a clear ``up`` regime.
       - PUT  confirmation = fraction of peers in a clear ``down`` regime.
     The focal symbol itself is excluded from the aggregate so the
     score only reflects *sibling* strength, not self-confirmation.

Everything is best-effort: peers that are too thin (e.g. <60 bars of
history) are silently skipped with ``label="unknown"`` so the UI can
grey them out, and a missing sector mapping returns an empty payload
with a descriptive ``reason``.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from cache import ScannerCache
from indicators import trend_regime
from sectors import SECTOR_NAME, SYMBOL_TO_SECTOR


# Trading-day horizons rendered as columns in the peer table. Keep
# this ordered ascending — the UI iterates it for column headers.
DEFAULT_LOOKBACKS: List[int] = [7, 14, 30, 60, 90]

# Minimum bars required before we bother running the trend / pct-change
# math. ``trend_regime`` needs ``sma_period + slope_window`` bars to
# produce a meaningful slope, and ``90`` is the longest lookback we
# report. Fall back to "unknown" below this floor so the UI doesn't
# render garbage for newly listed symbols.
_MIN_BARS_FOR_TREND = 50 + 10  # SMA50 + slope window
_MIN_BARS_FOR_PCT = 95         # longest lookback (90) + small margin


def _pct_change_n(closes: pd.Series, n: int) -> Optional[float]:
    """Signed fractional change between the last close and the close
    ``n`` bars earlier.

    Returns ``None`` when history is too short so the UI can render a
    blank cell instead of ``0.00 %`` (which would misleadingly imply
    "no move").
    """
    s = closes.dropna()
    if len(s) <= n:
        return None
    old = float(s.iloc[-(n + 1)])
    new = float(s.iloc[-1])
    if old == 0 or not np.isfinite(old) or not np.isfinite(new):
        return None
    return (new - old) / old


def _peers_in_sector(focal: str, sector_etf: str) -> List[str]:
    """All single-stock peers sharing the same SPDR sector bucket,
    sorted alphabetically and excluding the focal symbol itself.
    """
    focal_u = focal.upper()
    return sorted(
        sym for sym, etf in SYMBOL_TO_SECTOR.items()
        if etf == sector_etf and sym.upper() != focal_u
    )


def _analyze_one(
    symbol: str,
    bars: pd.DataFrame,
    sma_period: int,
    slope_window: int,
    lookbacks: List[int],
) -> Dict[str, Any]:
    """Build a single peer row. Handles thin / empty series gracefully."""
    row: Dict[str, Any] = {
        "symbol": symbol,
        "label": "unknown",
        "price": None,
        "sma": None,
        "sma_slope": None,
        "price_vs_sma_pct": None,
        "pct_change": {str(n): None for n in lookbacks},
        "bars": int(len(bars)) if bars is not None else 0,
    }
    if bars is None or bars.empty or "close" not in bars.columns:
        return row

    closes = bars["close"].astype(float)
    if len(closes.dropna()) >= _MIN_BARS_FOR_TREND:
        tr = trend_regime(closes, sma_period=sma_period, slope_window=slope_window)
        row.update({
            "label": tr.label,
            "price": float(closes.iloc[-1]),
            "sma": tr.sma_value,
            "sma_slope": tr.sma_slope,
            "price_vs_sma_pct": tr.price_vs_sma_pct,
        })
    elif len(closes.dropna()) > 0:
        # Not enough for a trend call, but we can still show the price
        # so the user can sanity-check the peer is trading.
        row["price"] = float(closes.iloc[-1])

    if len(closes.dropna()) >= _MIN_BARS_FOR_PCT or len(closes.dropna()) > min(lookbacks):
        # Compute each lookback independently — shorter windows still
        # produce values for symbols that fall short of the 90d floor.
        for n in lookbacks:
            row["pct_change"][str(n)] = _pct_change_n(closes, n)

    return row


def peer_analysis(
    symbol: str,
    cache: ScannerCache,
    *,
    sma_period: int = 50,
    slope_window: int = 10,
    lookbacks: Optional[List[int]] = None,
    include_focal: bool = True,
) -> Dict[str, Any]:
    """Return a full peer/sector confirmation payload for ``symbol``.

    Parameters
    ----------
    symbol
        The focal ticker. Sector membership is resolved from
        :data:`sectors.SYMBOL_TO_SECTOR`; unmapped symbols return a
        stub payload with ``reason`` set.
    cache
        The shared :class:`ScannerCache`. Only read operations are
        performed so concurrent scans are safe.
    sma_period, slope_window
        Forwarded to :func:`indicators.trend_regime`. Defaults match
        the live scanner / backtester so peer trend labels line up
        with the focal candidate's trend cell.
    lookbacks
        Trading-day horizons to include as % change columns. Defaults
        to :data:`DEFAULT_LOOKBACKS` (``[7, 14, 30, 60, 90]``).
    include_focal
        When True, the focal symbol is included in the returned peer
        list with ``is_focal=True`` so the UI can visually pin it at
        the top. Aggregate confirmation counts always exclude the
        focal regardless of this flag.
    """
    lbs = list(lookbacks or DEFAULT_LOOKBACKS)
    sym_u = symbol.upper()
    sector_etf = SYMBOL_TO_SECTOR.get(sym_u)

    base: Dict[str, Any] = {
        "focal": sym_u,
        "sector_etf": sector_etf,
        "sector_name": SECTOR_NAME.get(sector_etf) if sector_etf else None,
        "lookbacks": lbs,
        "peers": [],
        "focal_row": None,
        "aggregate": {
            "total": 0,
            "up": 0,
            "down": 0,
            "flat": 0,
            "unknown": 0,
            "call_confirm_pct": None,
            "put_confirm_pct": None,
        },
        "reason": None,
    }
    if sector_etf is None:
        base["reason"] = "no sector mapping for symbol"
        return base

    # Always compute the focal row so the UI can render it inline.
    try:
        focal_bars = cache.bars_get(sym_u)
    except Exception:  # noqa: BLE001
        focal_bars = pd.DataFrame()
    focal_row = _analyze_one(sym_u, focal_bars, sma_period, slope_window, lbs)
    focal_row["is_focal"] = True
    base["focal_row"] = focal_row

    # Build peer rows. Symbols missing from the bars cache simply
    # don't appear (common for the sector ETF's long tail of peers
    # that aren't in the scanned universe).
    rows: List[Dict[str, Any]] = []
    for peer_sym in _peers_in_sector(sym_u, sector_etf):
        try:
            bars = cache.bars_get(peer_sym)
        except Exception:  # noqa: BLE001
            continue
        if bars is None or bars.empty:
            continue
        row = _analyze_one(peer_sym, bars, sma_period, slope_window, lbs)
        row["is_focal"] = False
        rows.append(row)

    # Sort: trend-up peers first, then flat, then trend-down, with
    # larger SMA slope magnitude breaking ties. This puts the
    # strongest directional agreement at the top for both CALL and
    # PUT contexts — the frontend then decides how to present them.
    label_rank = {"up": 0, "flat": 1, "down": 2, "unknown": 3}

    def _sort_key(r: Dict[str, Any]) -> tuple:
        slope = r.get("sma_slope")
        slope_mag = abs(slope) if isinstance(slope, (int, float)) and np.isfinite(slope) else 0.0
        return (label_rank.get(r.get("label", "unknown"), 3), -slope_mag, r["symbol"])

    rows.sort(key=_sort_key)
    base["peers"] = rows

    # Aggregate counts (focal EXCLUDED so "7 of 9 confirm" reflects
    # sibling behaviour, not self-agreement).
    agg = base["aggregate"]
    for r in rows:
        agg["total"] += 1
        lbl = r.get("label", "unknown")
        if lbl in ("up", "down", "flat", "unknown"):
            agg[lbl] += 1
    if agg["total"] > 0:
        agg["call_confirm_pct"] = round(agg["up"] / agg["total"] * 100.0, 1)
        agg["put_confirm_pct"] = round(agg["down"] / agg["total"] * 100.0, 1)

    if include_focal and focal_row is not None:
        # Put focal at the TOP of the displayed list, visually pinned
        # by the UI. Aggregate already excludes it, so this is purely
        # cosmetic.
        base["peers"].insert(0, focal_row)

    return base
